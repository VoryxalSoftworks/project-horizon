"""HTTP routes of the ingestion module. Keep handlers thin."""

from fastapi import APIRouter

router = APIRouter(tags=["ingestion"])
