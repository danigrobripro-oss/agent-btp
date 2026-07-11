from sqlalchemy import create_engine, Column, Integer, String, Text, ForeignKey, DateTime, func
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///batiswift.db")
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

class Artisan(Base):
    __tablename__ = "artisans"
    id = Column(Integer, primary_key=True, autoincrement=True)
    nom = Column(String(100), nullable=False)
    email = Column(String(150), unique=True, nullable=False)
    password = Column(String(255), nullable=False)   # hashé
    telephone = Column(String(20))
    ville = Column(String(100))
    rayon = Column(Integer, default=30)              # km
    date_inscription = Column(DateTime, server_default=func.now())

    leads_achetes = relationship("Lead", back_populates="artisan")

class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True, autoincrement=True)
    client_nom = Column(String(100))
    client_telephone = Column(String(20))
    client_ville = Column(String(100))
    description = Column(Text)
    type_travaux = Column(String(50))
    urgence = Column(String(20))
    statut = Column(String(20), default="disponible")  # disponible / acheté / qualifié
    artisan_id = Column(Integer, ForeignKey("artisans.id"), nullable=True)
    date_creation = Column(DateTime, server_default=func.now())
    photos = Column(Text)                              # URLs base64 séparées par "||"
    tags = Column(Text)                                # JSON
    historique = Column(Text)                          # historique conversation

    artisan = relationship("Artisan", back_populates="leads_achetes")

def init_db():
    Base.metadata.create_all(bind=engine)
                
         
