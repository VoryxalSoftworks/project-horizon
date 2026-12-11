"""HTTP routes of the tenancy module. Keep handlers thin."""

from fastapi import APIRouter

router = APIRouter(tags=["tenancy"])
