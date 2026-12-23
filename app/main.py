try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles


from .routers import health, auth
from .routers import otp_stub, category, business, admin, transactions, subscribers, beneficiaries, upload, employees, portal
from .routers import password_reset
from .routers import business_referrals
from .config import Settings
from .deps.access import guard
from pathlib import Path
import logging


settings = Settings()

# Every route needs a login unless app/deps/access.py says otherwise.
app = FastAPI(title="WINGS Backend", dependencies=[Depends(guard)])

# Enable CORS for cross-origin requests from frontend (localhost and Netlify deployed app)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "https://aquamarine-frangipane-02b784.netlify.app",
    ],
    allow_origin_regex=r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(otp_stub.router)
app.include_router(category.router)
app.include_router(business.router)
app.include_router(admin.router)
app.include_router(transactions.router)
app.include_router(subscribers.router)
app.include_router(beneficiaries.router)
app.include_router(upload.router)
app.include_router(employees.router)
app.include_router(portal.router)
app.include_router(password_reset.router)
app.include_router(business_referrals.router)

# mount media directory (ensure it exists first)
media_root = settings.MEDIA_ROOT
try:
    # settings.MEDIA_ROOT property ensures creation, but double-check here
    Path(media_root).mkdir(parents=True, exist_ok=True)
    app.mount("/media", StaticFiles(directory=media_root), name="media")
except Exception as exc:
    # fallback: log and continue without mounting to avoid crashing the app
    logging.error("Failed to mount media directory %s: %s", media_root, exc)

from .database import init_db

from . import database as _database
from .services.renewal_reminders import start_renewal_reminder_loop

@app.on_event("startup")
async def on_startup():
    await init_db()
    # Background job: notify subscribers one month before their renewal date.
    start_renewal_reminder_loop(lambda: _database.async_session)

@app.get("/ready")
async def ready():
    return {"status": "ok"}
