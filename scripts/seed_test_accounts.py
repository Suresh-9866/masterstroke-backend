"""
Seed 5 test subscribers and 5 test beneficiaries for integration testing.

Run from the backend folder (uses DATABASE_URL from .env):
    python scripts/seed_test_accounts.py

Safe to run more than once: existing accounts with the same phone number are
updated (password reset to the test password), not duplicated.

Login: Subscriber / Beneficiary portal -> "Password" tab -> phone + password.
"""
import sys
from pathlib import Path

backend_dir = str(Path(__file__).resolve().parents[1])
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

import asyncio
from datetime import datetime
from sqlalchemy import select, or_
from app import database
from app.database import init_db
from app.models.subscriber import Subscriber
from app.models.beneficiary import Beneficiary
from app.routers.portal import hash_password

TEST_PASSWORD = "Wings@123"

SUBSCRIBERS = [
    # phone, owner, business, category, location
    ("9000000101", "Test Subscriber One", "Test Agro Traders", "Agriculture", "Vellore"),
    ("9000000102", "Test Subscriber Two", "Test Fitness Studio", "Fitness", "Katpadi"),
    ("9000000103", "Test Subscriber Three", "Test Digital Services", "IT & Digital Services", "Chennai"),
    ("9000000104", "Test Subscriber Four", "Test Biryani House", "Food & Catering", "Ranipet"),
    ("9000000105", "Test Subscriber Five", "Test Travel Desk", "Travel", "Arcot"),
]

BENEFICIARIES = [
    # phone, name, occupation, qualification, location
    ("9000000201", "Test Beneficiary One", "Sales Executive", "B.Com", "Vellore"),
    ("9000000202", "Test Beneficiary Two", "Software Trainee", "B.E (CSE)", "Katpadi"),
    ("9000000203", "Test Beneficiary Three", "Accountant", "M.Com", "Chennai"),
    ("9000000204", "Test Beneficiary Four", "Marketing Associate", "MBA", "Ranipet"),
    ("9000000205", "Test Beneficiary Five", "Student", "B.Sc", "Arcot"),
]


async def seed():
    await init_db()
    today = datetime.utcnow().strftime("%Y-%m-%d")

    # init_db may switch to the local SQLite fallback, so read the session
    # factory after it runs.
    async with database.async_session() as session:
        for phone, owner, business, category, location in SUBSCRIBERS:
            res = await session.execute(
                select(Subscriber).where(
                    or_(Subscriber.phone.like(f"%{phone}%"), Subscriber.whatsapp_number.like(f"%{phone}%"))
                )
            )
            sub = res.scalars().first()
            if not sub:
                sub = Subscriber(
                    business_name=business,
                    business_category=category,
                    owner_name=owner,
                    phone=phone,
                    whatsapp_number=phone,
                    location=location,
                    address=f"Test address, {location}, Tamil Nadu",
                    joined_date=today,
                    is_deleted=False,
                )
                session.add(sub)
                action = "Created"
            else:
                sub.is_deleted = False
                action = "Updated"
            sub.password_hash = hash_password(TEST_PASSWORD)
            sub.is_password_set = True
            print(f"{action} subscriber   {phone} / {TEST_PASSWORD}  ({business})")

        for phone, name, occupation, qualification, location in BENEFICIARIES:
            res = await session.execute(
                select(Beneficiary).where(
                    or_(Beneficiary.whatsapp_number.like(f"%{phone}%"), Beneficiary.referrer_phone.like(f"%{phone}%"))
                )
            )
            ben = res.scalars().first()
            if not ben:
                ben = Beneficiary(
                    beneficiary_name=name,
                    whatsapp_number=phone,
                    status="Active",
                    occupation=occupation,
                    qualification=qualification,
                    location=location,
                    address=f"Test address, {location}, Tamil Nadu",
                    joined_date=today,
                    is_deleted=False,
                )
                session.add(ben)
                action = "Created"
            else:
                ben.is_deleted = False
                ben.status = "Active"
                action = "Updated"
            ben.password_hash = hash_password(TEST_PASSWORD)
            ben.is_password_set = True
            print(f"{action} beneficiary  {phone} / {TEST_PASSWORD}  ({name})")

        await session.commit()
    print("Test accounts ready.")


if __name__ == "__main__":
    asyncio.run(seed())
