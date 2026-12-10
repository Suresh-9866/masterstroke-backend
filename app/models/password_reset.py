from sqlalchemy import Column, Integer, String, DateTime, Boolean
from datetime import datetime
from . import Base


class PortalPasswordReset(Base):
    """One "Forgot password" attempt by a portal member (subscriber).

    The row tracks the mobile OTP, and once the password is changed it doubles as the
    record the admin sees and acknowledges in the admin portal.
    """
    __tablename__ = "portal_password_resets"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_type = Column(String, nullable=False, index=True)  # "subscriber"
    user_id = Column(Integer, nullable=False, index=True)
    member_name = Column(String, nullable=True)
    business_name = Column(String, nullable=True)
    phone = Column(String, nullable=False, index=True)

    otp_hash = Column(String, nullable=False)
    otp_expires_at = Column(DateTime, nullable=False)
    otp_attempts = Column(Integer, default=0)
    otp_channel = Column(String, nullable=True)  # "console", "msg91", "whatsapp"
    verified_at = Column(DateTime, nullable=True)
    reset_token_hash = Column(String, nullable=True)
    reset_token_expires_at = Column(DateTime, nullable=True)

    # "OTP Sent" -> "Verified" -> "Completed" (or "Expired" / "Blocked")
    status = Column(String, default="OTP Sent", index=True)
    password_changed_at = Column(DateTime, nullable=True)
    request_ip = Column(String, nullable=True)

    acknowledged = Column(Boolean, default=False, index=True)
    acknowledged_by = Column(String, nullable=True)
    acknowledged_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
