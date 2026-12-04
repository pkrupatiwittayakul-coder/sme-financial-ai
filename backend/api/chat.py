"""Period-owned conversations over reviewable financial evidence."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.records import require_owned_period
from backend.database import ChatMessage, ChatSession, Company, Period, get_db
from backend.services.auth_service import get_current_user
from backend.services.chat_agent import answer_question

router = APIRouter()


class ChatRequest(BaseModel):
    period_id: Optional[int] = Field(default=None, gt=0)
    compare_period_id: Optional[int] = Field(default=None, gt=0)
    session_id: Optional[int] = Field(default=None, gt=0)
    message: str = Field(min_length=1, max_length=4000)
    history: Optional[list] = None  # Older clients send this. The server owns conversation history.


def _reply(period_id, data, db, user):
    if not period_id or not data.message.strip():
        raise HTTPException(422, "Choose a period and enter a question.")
    period = require_owned_period(period_id, db, user)
    comparison = None
    if data.compare_period_id is not None:
        comparison = db.query(Period).filter_by(id=data.compare_period_id, company_id=period.company_id).first()
        if comparison is None:
            raise HTTPException(404, "Comparison period not found")
        if comparison.id == period.id:
            raise HTTPException(422, "Choose a different period for comparison.")

    session = None
    previous = []
    if data.session_id is not None:
        session = db.query(ChatSession).filter_by(id=data.session_id, period_id=period.id).first()
        if session is None:
            raise HTTPException(404, "Chat session not found")
        previous_reply = (db.query(ChatMessage).filter_by(session_id=session.id, role="assistant")
                          .order_by(ChatMessage.id.desc()).first())
        if previous_reply:
            previous = previous_reply.evidence or []

    result = answer_question(db, period, data.message.strip(), comparison, previous)
    if session is None:
        session = ChatSession(period_id=period.id)
        db.add(session)
        db.flush()
    db.add_all([
        ChatMessage(session_id=session.id, role="user", content=data.message, evidence=[]),
        ChatMessage(session_id=session.id, role="assistant", content=result["answer"], evidence=result["sources"]),
    ])
    db.commit()
    return {**result, "session_id": session.id, "evidence": _labels(result["sources"])}


def _labels(sources):
    # History created before structured citations contains plain strings.
    return [item["label"] if isinstance(item, dict) else item for item in sources]


@router.post("/")
def chat(data: ChatRequest, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _reply(data.period_id, data, db, user)


@router.post("/{period_id}")
def chat_by_period(period_id: int, data: ChatRequest, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if data.period_id is not None and data.period_id != period_id:
        raise HTTPException(422, "The request contains two different reporting periods.")
    return _reply(period_id, data, db, user)


@router.get("/history/{session_id}")
def get_history(session_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    session = (db.query(ChatSession).join(Period).join(Company)
               .filter(ChatSession.id == session_id, Company.user_id == user.id).first())
    if session is None:
        raise HTTPException(404, "Chat session not found")
    messages = db.query(ChatMessage).filter_by(session_id=session.id).order_by(ChatMessage.id)
    return [{"role": msg.role, "content": msg.content, "evidence": _labels(msg.evidence or []),
             "sources": [s for s in msg.evidence or [] if isinstance(s, dict)], "timestamp": str(msg.created_at)}
            for msg in messages]
