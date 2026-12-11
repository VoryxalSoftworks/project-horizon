"""HTTP routes of the catalog module. Keep handlers thin."""

from fastapi import APIRouter

router = APIRouter(tags=["catalog"])
