import json
import os
from urllib.parse import urlparse
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Dict, Any, Optional

app = FastAPI(title="Crowd-Sourced Web GIS API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DATABASE_URL = os.getenv("DATABASE_URL")

if DATABASE_URL:
    parsed = urlparse(DATABASE_URL)
    DB_CONFIG = {
        "dbname": parsed.path.lstrip("/"),
        "user": parsed.username,
        "password": parsed.password,
        "host": parsed.hostname,
        "port": parsed.port or 5432,
    }
else:
    DB_CONFIG = {
        "dbname": os.getenv("PG_DBNAME", "crowdfield_gis"),
        "user": os.getenv("PG_USER", "postgres"),
        "password": os.getenv("PG_PASSWORD", "CHANGE_ME_LOCALLY"),
        "host": os.getenv("PG_HOST", "localhost"),
        "port": os.getenv("PG_PORT", "5432"),
    }

def get_db_connection():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)

class FeatureCreate(BaseModel):
    title: str
    category: str
    description: Optional[str] = ""
    geometry: Dict[str, Any]

class ContainmentCheckRequest(BaseModel):
    geometry: Dict[str, Any]

@app.get("/api/features")
def get_features():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        query = """
            SELECT 
                f.id, 
                f.title, 
                f.category, 
                f.description, 
                f.created_at,
                ST_AsGeoJSON(f.geom)::json AS geometry,
                ROUND((ST_Area(f.geom::geography) / 10000.0)::numeric, 3) AS area_hectares,
                ROUND(ST_Length(f.geom::geography)::numeric, 2) AS length_meters,
                (
                    SELECT STRING_AGG(p.title, ', ')
                    FROM field_reports p
                    WHERE p.id <> f.id
                      AND ST_GeometryType(p.geom) IN ('ST_Polygon', 'ST_MultiPolygon')
                      AND ST_Contains(p.geom, f.geom)
                ) AS inside_zones
            FROM field_reports f
            ORDER BY f.created_at DESC;
        """
        cur.execute(query)
        rows = cur.fetchall()

        features = []
        for row in rows:
            features.append({
                "type": "Feature",
                "geometry": row["geometry"],
                "properties": {
                    "id": row["id"],
                    "title": row["title"],
                    "category": row["category"],
                    "description": row["description"],
                    "area_hectares": float(row["area_hectares"]) if row["area_hectares"] else 0,
                    "length_meters": float(row["length_meters"]) if row["length_meters"] else 0,
                    "inside_zones": row["inside_zones"] or "",
                    "created_at": row["created_at"].isoformat()
                }
            })

        return {
            "type": "FeatureCollection",
            "features": features
        }
    finally:
        cur.close()
        conn.close()

@app.post("/api/check-containment")
def check_containment(req: ContainmentCheckRequest):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        geom_json = json.dumps(req.geometry)
        query = """
            SELECT id, title, category
            FROM field_reports
            WHERE ST_GeometryType(geom) IN ('ST_Polygon', 'ST_MultiPolygon')
              AND ST_Contains(geom, ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326));
        """
        cur.execute(query, (geom_json,))
        matches = cur.fetchall()
        return {"containing_polygons": matches}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Containment query error: {str(e)}")
    finally:
        cur.close()
        conn.close()

@app.post("/api/features")
def create_feature(feature: FeatureCreate):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        geom_json = json.dumps(feature.geometry)
        query = """
            INSERT INTO field_reports (title, category, description, geom)
            VALUES (%s, %s, %s, ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))
            RETURNING id;
        """
        cur.execute(query, (feature.title, feature.category, feature.description, geom_json))
        new_id = cur.fetchone()["id"]
        conn.commit()
        return {"status": "success", "id": new_id}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=f"Spatial insert error: {str(e)}")
    finally:
        cur.close()
        conn.close()

@app.delete("/api/features/{feature_id}")
def delete_feature(feature_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM field_reports WHERE id = %s RETURNING id;", (feature_id,))
        deleted = cur.fetchone()
        if not deleted:
            raise HTTPException(status_code=404, detail="Feature not found")
        conn.commit()
        return {"status": "deleted", "id": deleted["id"]}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=f"Delete error: {str(e)}")
    finally:
        cur.close()
        conn.close()

@app.get("/api/export/geojson")
def export_geojson():
    data = get_features()
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": "attachment; filename=field_reports.geojson"}
    )