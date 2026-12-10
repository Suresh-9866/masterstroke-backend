from datetime import datetime

from sqlalchemy import Column, DateTime, Float, Integer, String, Text

from . import Base


class BusinessReferralGiven(Base):
    """One "Business Referral Given" entry: subscriber A gave business worth `amount` to subscriber B.

    Each entry also writes a GIVEN row to A's portal_transactions and a RECEIVED row to B's,
    so existing totals, dashboards and admin lists keep working. Reward points go to the giver only.
    """

    __tablename__ = "business_referrals_given"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    giver_subscriber_id = Column(Integer, nullable=False, index=True)
    giver_business_name = Column(String, nullable=False)
    giver_owner_name = Column(String, nullable=True)
    receiver_subscriber_id = Column(Integer, nullable=False, index=True)
    receiver_business_name = Column(String, nullable=False)
    receiver_owner_name = Column(String, nullable=True)
    receiver_category = Column(String, nullable=True)
    amount = Column(Float, nullable=False, default=0.0)
    description = Column(Text, nullable=True)
    reward_points = Column(Integer, nullable=False, default=0)
    attachments = Column(Text, nullable=True)  # JSON list of uploaded invoice / purchase photo URLs
    source = Column(String, nullable=False, default="manual")  # "manual" or "qr"
    transaction_date = Column(String, nullable=False)
    given_transaction_id = Column(Integer, nullable=True)
    received_transaction_id = Column(Integer, nullable=True)
    whatsapp_status = Column(String, nullable=True)  # "sent", "not_configured", "failed", "no_number"
    created_at = Column(DateTime, default=datetime.utcnow)
