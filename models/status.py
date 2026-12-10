from sqlalchemy import Column, Integer, String, Text, DateTime
from database import Base, utc_now


class ApartmentStatusNote(Base):
    __tablename__ = "apartment_status_notes"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    message = Column(Text, nullable=False)
    author = Column(String(50), nullable=False, default="Tamir")
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
    created_at = Column(DateTime, default=utc_now)
