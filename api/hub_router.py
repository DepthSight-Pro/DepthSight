# api/hub_router.py
import asyncio
import logging
import os
import time
import hashlib
import httpx
import random
import re
from datetime import date, datetime, timezone, timedelta, time as dt_time
from typing import List, Dict, Optional, Literal, Any
from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    status,
    Request,
    Header,
    Query,
    Response,
)
from sqlalchemy import func, or_, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from .database import get_db
from . import schemas, crud, models
from .auth import get_current_user
from .rate_limiter import limiter, get_limit_value
from .plans import plans_config
from .audit_logger import audit_logger, AuditEventType, get_client_ip as audit_client_ip

import hmac

from .wallet_auth import (
    verify_ownership_signature,
    ownership_message_hash,
    OWNERSHIP_PURPOSE_BIND,
    OWNERSHIP_PURPOSE_REVOKE,
    OWNERSHIP_AUTH_TTL_SECONDS,
)

logger = logging.getLogger(__name__)

APP_VERSION = os.getenv("APP_VERSION", "1.0.1")

HUB_ADMIN_API_KEY = os.getenv("HUB_ADMIN_API_KEY")


def sign_admin_name(author_name: str, key: Optional[str]) -> str:
    if not key or not author_name:
        return author_name
    sig = hmac.new(key.encode(), author_name.encode(), hashlib.sha256).hexdigest()[:12]
    return f"{author_name}[a:{sig}]"


def verify_and_clean_admin_name(
    author_name: str, key: Optional[str]
) -> tuple[str, bool]:
    if not author_name:
        return "", False
    if not key:
        return author_name, False

    if "[a:" in author_name and author_name.endswith("]"):
        parts = author_name.rsplit("[a:", 1)
        if len(parts) == 2:
            original_name, sig_part = parts
            sig = sig_part[:-1]
            expected_sig = hmac.new(
                key.encode(), original_name.encode(), hashlib.sha256
            ).hexdigest()[:12]
            if hmac.compare_digest(sig, expected_sig):
                return original_name, True

    return author_name, False


def make_topic_response(topic: models.HubTopic) -> schemas.HubTopicResponse:
    clean_name, is_admin = verify_and_clean_admin_name(
        topic.author_name, HUB_ADMIN_API_KEY
    )
    res = schemas.HubTopicResponse.model_validate(topic)
    res.author_name = clean_name
    res.is_admin = is_admin
    return res


def make_topic_create_response(
    topic: models.HubTopic,
) -> schemas.HubTopicCreateResponse:
    clean_name, is_admin = verify_and_clean_admin_name(
        topic.author_name, HUB_ADMIN_API_KEY
    )
    res = schemas.HubTopicCreateResponse.model_validate(topic)
    res.author_name = clean_name
    res.is_admin = is_admin
    return res


def make_comment_response(comment: models.HubComment) -> schemas.HubCommentResponse:
    clean_name, is_admin = verify_and_clean_admin_name(
        comment.author_name, HUB_ADMIN_API_KEY
    )
    res = schemas.HubCommentResponse.model_validate(comment)
    res.author_name = clean_name
    res.is_admin = is_admin
    return res


def make_news_comment_response(
    comment: models.HubNewsComment,
) -> schemas.HubNewsCommentResponse:
    clean_name, is_admin = verify_and_clean_admin_name(
        comment.author_name, HUB_ADMIN_API_KEY
    )
    res = schemas.HubNewsCommentResponse.model_validate(comment)
    res.author_name = clean_name
    res.is_admin = is_admin
    return res


def _ensure_ticket_owner(
    ticket: models.SupportTicket, current_user: models.User, action: str
) -> None:
    """Refuse access to a support ticket that belongs to somebody else."""
    if current_user.role == "admin" or str(ticket.user_id) == str(current_user.id):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Not authorized to {action} this ticket.",
    )


async def get_optional_current_user(
    request: Request,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
) -> Optional[models.User]:
    """Resolve the caller when a valid bearer token is supplied."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        from .auth import get_current_user_from_token

        return await get_current_user_from_token(token, db)
    except Exception:
        return None


router = APIRouter(prefix="/api/v1/hub", tags=["Federation Hub"])


@router.get("/strategies", response_model=List[schemas.HubTopicResponse])
async def get_hub_strategies(db: AsyncSession = Depends(get_db)):
    """
    Returns a list of verified free strategy templates from DB (with seeding fallback).
    """
    try:
        strategies = await crud.get_hub_strategies(db)
        return [make_topic_response(s) for s in strategies]
    except Exception as e:
        logger.error(f"Error getting verified strategies: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve strategies.",
        )


@router.post(
    "/strategies",
    response_model=schemas.HubTopicResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_hub_strategy(
    strategy: schemas.HubStrategy,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to publish a new verified strategy preset.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to publish verified strategies.",
        )

    try:
        new_strat = await crud.create_hub_strategy(db, strategy_data=strategy)
        await db.commit()
        await db.refresh(new_strat)
        return new_strat
    except Exception as e:
        logger.error(f"Error publishing verified strategy: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to publish strategy.",
        )


@router.delete("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_hub_strategy(
    strategy_id: str,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to delete a verified strategy preset.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to delete verified strategies.",
        )

    try:
        await crud.delete_hub_strategy(db, strategy_id=strategy_id)
        await db.commit()
        return
    except Exception as e:
        logger.error(f"Error deleting verified strategy: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete strategy.",
        )


@router.get("/news", response_model=List[schemas.HubNewsResponse])
async def get_hub_news(db: AsyncSession = Depends(get_db)):
    """
    Returns a list of latest news and releases from DB (with seeding fallback).
    """
    try:
        news = await crud.get_hub_news(db)
        return news
    except Exception as e:
        logger.error(f"Error getting hub news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve news.",
        )


@router.post(
    "/news", response_model=schemas.HubNewsResponse, status_code=status.HTTP_201_CREATED
)
async def post_hub_news(
    news_item: schemas.HubNews,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to publish a new platform news update.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to publish news.",
        )

    try:
        new_news = await crud.create_hub_news(db, news_data=news_item)
        await db.commit()
        await db.refresh(new_news)
        return new_news
    except Exception as e:
        logger.error(f"Error publishing news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to publish news.",
        )


@router.delete("/news/{news_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_hub_news(
    news_id: int,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to delete a platform news update.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to delete news.",
        )

    try:
        await crud.delete_hub_news(db, news_id=news_id)
        await db.commit()
        return
    except Exception as e:
        logger.error(f"Error deleting news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete news.",
        )


@router.post("/news/{news_id}/like", response_model=schemas.HubNewsResponse)
async def like_news_item(news_id: int, db: AsyncSession = Depends(get_db)):
    try:
        updated = await crud.like_hub_news(db, news_id=news_id)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="News item not found."
            )
        await db.commit()
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error liking news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to like news item.",
        )


@router.post("/news/{news_id}/pin", response_model=schemas.HubNewsResponse)
async def pin_news_item(
    news_id: int,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to pin news.",
        )

    try:
        updated = await crud.pin_hub_news(db, news_id=news_id, pin=True)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="News item not found."
            )
        await db.commit()
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error pinning news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to pin news item.",
        )


@router.post("/news/{news_id}/unpin", response_model=schemas.HubNewsResponse)
async def unpin_news_item(
    news_id: int,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to unpin news.",
        )

    try:
        updated = await crud.pin_hub_news(db, news_id=news_id, pin=False)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="News item not found."
            )
        await db.commit()
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unpinning news: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to unpin news item.",
        )


@router.post(
    "/news/{news_id}/comments",
    response_model=schemas.HubNewsCommentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_news_comment(
    news_id: int,
    comment: schemas.HubNewsCommentCreate,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    try:
        stmt = select(models.HubNewsItem).filter(models.HubNewsItem.id == news_id)
        res = await db.execute(stmt)
        if not res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="News item not found."
            )

        admin_key = None
        if authorization and authorization.startswith("Bearer "):
            admin_key = authorization.split(" ")[1]

        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            comment.author_name = sign_admin_name(
                comment.author_name, HUB_ADMIN_API_KEY
            )

        new_comment = await crud.create_hub_news_comment(
            db, news_id=news_id, comment_data=comment
        )
        await db.commit()
        await db.refresh(new_comment)
        return make_news_comment_response(new_comment)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting news comment: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to post comment.",
        )


@router.get(
    "/news/{news_id}/comments", response_model=List[schemas.HubNewsCommentResponse]
)
async def get_news_comments(news_id: int, db: AsyncSession = Depends(get_db)):
    try:
        comments = await crud.get_hub_news_comments(db, news_id=news_id)
        return [make_news_comment_response(c) for c in comments]
    except Exception as e:
        logger.error(f"Error retrieving news comments: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve comments.",
        )


@router.post(
    "/feedback", response_model=Dict[str, str], status_code=status.HTTP_201_CREATED
)
@limiter.limit(get_limit_value("hub_feedback"))
async def post_hub_feedback(
    feedback: schemas.HubFeedbackCreate,
    request: Request,
    current_user: Optional[models.User] = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Receives feedback or bug reports, stores them in the database,
    and creates a corresponding admin support ticket.
    """
    try:
        # IP is not stored to respect complete user privacy
        await crud.create_hub_feedback(db, feedback_data=feedback, ip_address=None)

        # Find an admin or any user to associate with the support ticket (since user_id is required)
        from sqlalchemy.future import select
        from . import models

        assoc_user = current_user
        if assoc_user is None:
            stmt_admin = (
                select(models.User).filter(models.User.role == "admin").limit(1)
            )
            res_admin = await db.execute(stmt_admin)
            assoc_user = res_admin.scalars().first()

            if not assoc_user:
                stmt_any = select(models.User).order_by(models.User.id.asc()).limit(1)
                res_any = await db.execute(stmt_any)
                assoc_user = res_any.scalars().first()

        if assoc_user:
            email_info = (
                f"\n\nSender Email: {feedback.contact_email}"
                if feedback.contact_email
                else ""
            )
            ticket_context = {
                "is_anonymous": True,
                "contact_email": feedback.contact_email,
            }
            db_ticket = models.SupportTicket(
                user_id=assoc_user.id,
                subject=f"[Hub Feedback] {feedback.category.upper()}",
                category=feedback.category,
                description=f"{feedback.text}{email_info}",
                status="OPEN",
                context=ticket_context,
            )
            db.add(db_ticket)

        await db.commit()

        ticket_id = None
        if assoc_user:
            await db.refresh(db_ticket)
            ticket_id = str(db_ticket.id)

        response_data = {
            "status": "success",
            "message": "Feedback submitted successfully.",
        }
        if ticket_id:
            response_data["ticket_id"] = ticket_id

        return response_data
    except Exception as e:
        logger.error(f"Error saving hub feedback: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to submit feedback.",
        )


@router.get("/topics", response_model=List[schemas.HubTopicResponse])
async def get_hub_topics(
    type: Literal["strategy", "discussion"] = "strategy",
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieves all topics from the Hub filtered by type ('strategy' or 'discussion').
    """
    try:
        topics = await crud.get_hub_topics(db, topic_type=type)
        return [make_topic_response(t) for t in topics]
    except Exception as e:
        logger.error(f"Error retrieving hub topics: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve topics.",
        )


@router.post(
    "/topics",
    response_model=schemas.HubTopicCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(get_limit_value("hub_topics"))
async def post_hub_topic(
    request: Request,
    topic: schemas.HubTopicCreate,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Publishes a new topic (strategy idea or discussion) to the Hub.
    """
    try:
        admin_key = None
        if authorization and authorization.startswith("Bearer "):
            admin_key = authorization.split(" ")[1]

        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            topic.author_name = sign_admin_name(topic.author_name, HUB_ADMIN_API_KEY)

        new_topic = await crud.create_hub_topic(db, topic_data=topic)
        await db.commit()
        await db.refresh(new_topic)
        return make_topic_create_response(new_topic)
    except Exception as e:
        logger.error(f"Error creating hub topic: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to publish topic.",
        )


@router.post("/topics/{topic_id}/like", response_model=schemas.HubTopicResponse)
@limiter.limit(get_limit_value("hub_like"))
async def like_hub_topic(
    request: Request,
    topic_id: str,
    db: AsyncSession = Depends(get_db),
):
    """
    Increments upvotes count for a topic.
    """
    try:
        updated_topic = await crud.like_hub_topic(db, topic_id=topic_id)
        if not updated_topic:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
            )
        await db.commit()
        await db.refresh(updated_topic)
        return make_topic_response(updated_topic)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error liking topic {topic_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update likes count.",
        )


@router.get(
    "/topics/{topic_id}/comments", response_model=List[schemas.HubCommentResponse]
)
async def get_hub_comments(topic_id: str, db: AsyncSession = Depends(get_db)):
    """
    Retrieves comments for a specific Hub topic.
    """
    try:
        comments = await crud.get_hub_comments(db, topic_id=topic_id)
        return [make_comment_response(c) for c in comments]
    except Exception as e:
        logger.error(
            f"Error retrieving comments for topic {topic_id}: {e}", exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve comments.",
        )


@router.post(
    "/topics/{topic_id}/comments",
    response_model=schemas.HubCommentResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(get_limit_value("hub_comments"))
async def post_hub_comment(
    request: Request,
    topic_id: str,
    comment: schemas.HubCommentCreate,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Adds a new comment to a specific Hub topic.
    """
    try:
        admin_key = None
        if authorization and authorization.startswith("Bearer "):
            admin_key = authorization.split(" ")[1]

        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            comment.author_name = sign_admin_name(
                comment.author_name, HUB_ADMIN_API_KEY
            )

        new_comment = await crud.create_hub_comment(
            db, topic_id=topic_id, comment_data=comment
        )
        await db.commit()
        await db.refresh(new_comment)
        return make_comment_response(new_comment)
    except Exception as e:
        logger.error(f"Error creating comment for topic {topic_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to submit comment.",
        )


@router.delete("/topics/{topic_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_hub_topic(
    topic_id: str,
    delete_token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Deletes a topic from the Federation Hub.
    Requires either the topic's delete_token or the central hub admin API key.
    """
    try:
        from sqlalchemy.future import select
        from . import models

        stmt = select(models.HubTopic).filter(models.HubTopic.id == topic_id)
        result = await db.execute(stmt)
        topic = result.scalars().first()
        if not topic:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
            )

        authorized = False

        if HUB_ADMIN_API_KEY:
            admin_key = None
            if authorization and authorization.startswith("Bearer "):
                admin_key = authorization.split(" ")[1]
            elif delete_token == HUB_ADMIN_API_KEY:
                admin_key = delete_token

            if admin_key == HUB_ADMIN_API_KEY:
                authorized = True

        if not authorized and delete_token and topic.delete_token:
            if delete_token == topic.delete_token:
                authorized = True

        if not authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to delete this topic.",
            )

        await crud.delete_hub_topic(db, topic_id=topic_id)
        await db.commit()
        return
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting topic {topic_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete topic.",
        )


@router.post("/topics/{topic_id}/verify", response_model=schemas.HubTopicResponse)
async def verify_topic(
    topic_id: str,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to verify a community strategy topic, adding it to presets.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to verify topics.",
        )

    try:
        updated = await crud.verify_hub_topic(db, topic_id=topic_id)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
            )
        await db.commit()
        await db.refresh(updated)
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error verifying topic {topic_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify topic.",
        )


@router.post("/topics/{topic_id}/unverify", response_model=schemas.HubTopicResponse)
async def unverify_topic(
    topic_id: str,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows Admin to unverify a strategy topic, removing it from presets.
    """
    admin_key = None
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]

    if not HUB_ADMIN_API_KEY or admin_key != HUB_ADMIN_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to unverify topics.",
        )

    try:
        updated = await crud.unverify_hub_topic(db, topic_id=topic_id)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
            )
        await db.commit()
        await db.refresh(updated)
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unverifying topic {topic_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to unverify topic.",
        )


@router.get(
    "/tickets/{ticket_id}/status", response_model=schemas.SupportTicketStatusResponse
)
async def get_hub_ticket_status(
    ticket_id: str,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns public details (status, subject, category) of a support ticket.
    Authenticated by knowing the unguessable ticket_id UUID.
    """
    try:
        from sqlalchemy.future import select
        from . import models

        result = await db.execute(
            select(models.SupportTicket).where(models.SupportTicket.id == ticket_id)
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        _ensure_ticket_owner(ticket, current_user, "view")
        return ticket
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting ticket status: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve ticket status.",
        )


@router.patch(
    "/tickets/{ticket_id}/status", response_model=schemas.SupportTicketStatusResponse
)
async def update_hub_ticket_status(
    ticket_id: str,
    status_in: Dict[str, str],
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Allows a remote user to update their support ticket status (e.g. close it).
    """
    try:
        from sqlalchemy.future import select
        from . import models

        result = await db.execute(
            select(models.SupportTicket).where(models.SupportTicket.id == ticket_id)
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        _ensure_ticket_owner(ticket, current_user, "update")

        new_status = status_in.get("status")
        if new_status:
            if new_status not in ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"]:
                raise HTTPException(status_code=400, detail="Invalid status.")
            ticket.status = new_status
            await db.commit()
            await db.refresh(ticket)
        return ticket
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating ticket status: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update ticket status.",
        )


@router.get(
    "/tickets/{ticket_id}/messages",
    response_model=List[schemas.SupportTicketMessageResponse],
)
async def get_hub_ticket_messages(
    ticket_id: str,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieves message history for a hub support ticket.
    """
    try:
        from sqlalchemy.future import select
        from . import models

        result = await db.execute(
            select(models.SupportTicket).where(models.SupportTicket.id == ticket_id)
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        _ensure_ticket_owner(ticket, current_user, "read messages for")

        msg_result = await db.execute(
            select(models.SupportTicketMessage)
            .where(models.SupportTicketMessage.ticket_id == ticket_id)
            .order_by(models.SupportTicketMessage.created_at.asc())
        )
        return msg_result.scalars().all()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting ticket messages: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve ticket messages.",
        )


@router.post(
    "/tickets/{ticket_id}/messages",
    response_model=schemas.SupportTicketMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(get_limit_value("hub_messages"))
async def post_hub_ticket_message(
    request: Request,
    ticket_id: str,
    msg_in: schemas.SupportTicketMessageCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Appends a user reply to a hub support ticket.
    """
    try:
        from sqlalchemy.future import select
        from . import models

        result = await db.execute(
            select(models.SupportTicket).where(models.SupportTicket.id == ticket_id)
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        _ensure_ticket_owner(ticket, current_user, "reply to")

        sender_name = msg_in.sender_name or current_user.username or "User"
        db_msg = models.SupportTicketMessage(
            ticket_id=ticket_id,
            sender_name=sender_name,
            text=msg_in.text,
            image=msg_in.image,
            is_admin=False,
        )
        db.add(db_msg)

        # Automatically reopen/set to OPEN when user replies
        ticket.status = "OPEN"

        await db.commit()
        await db.refresh(db_msg)
        return db_msg
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting ticket message: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to send message.",
        )


def get_client_ip(request: Request) -> Optional[str]:
    if not request:
        return None
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        # Use the LAST entry: the reverse proxy appends the actual peer
        # address, while client-supplied entries can be freely spoofed.
        parts = [p.strip() for p in forwarded_for.split(",")]
        for p in reversed(parts):
            if (
                p
                and p not in ("127.0.0.1", "localhost", "::1")
                and not (
                    p.startswith("192.168.")
                    or p.startswith("10.")
                    or p.startswith("172.16.")
                )
            ):
                return p
        return parts[-1]

    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()

    if request.client:
        return request.client.host
    return None


_cached_master_geo = None


async def get_master_hub_geo(request: Optional[Request] = None):
    global _cached_master_geo

    env_lat = os.getenv("HUB_LATITUDE")
    env_lon = os.getenv("HUB_LONGITUDE")
    if env_lat and env_lon:
        try:
            return {
                "lat": float(env_lat),
                "lon": float(env_lon),
                "city": os.getenv("HUB_CITY", "Central Hub"),
                "country": os.getenv("HUB_COUNTRY", ""),
            }
        except ValueError:
            pass

    if _cached_master_geo:
        return _cached_master_geo

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get("http://ip-api.com/json/")
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success":
                    _cached_master_geo = {
                        "lat": data.get("lat", 50.1109),
                        "lon": data.get("lon", 8.6821),
                        "city": data.get("city", "Frankfurt"),
                        "country": data.get("countryName")
                        or data.get("country", "Germany"),
                    }
                    return _cached_master_geo
    except Exception as e:
        logger.warning(f"Failed to auto-geolocate master hub IP: {e}")

    return {
        "lat": 50.1109,
        "lon": 8.6821,
        "city": "Frankfurt",
        "country": "Germany",
    }


async def geolocate_ip(ip: str):
    if (
        not ip
        or ip in ("127.0.0.1", "localhost", "::1")
        or ip.startswith("192.168.")
        or ip.startswith("10.")
        or ip.startswith("172.16.")
    ):
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(f"http://ip-api.com/json/{ip}")
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success":
                    return {
                        "lat": data.get("lat"),
                        "lon": data.get("lon"),
                        "city": data.get("city"),
                        "country": data.get("countryName") or data.get("country"),
                    }
    except Exception as e:
        logger.error(f"Error geolocating IP {ip}: {e}")
    return None


def get_random_test_coordinates():
    cities = [
        {"city": "Frankfurt", "country": "Germany", "lat": 50.11, "lon": 8.68},
        {"city": "New York", "country": "USA", "lat": 40.71, "lon": -74.00},
        {"city": "Singapore", "country": "Singapore", "lat": 1.35, "lon": 103.82},
        {"city": "London", "country": "UK", "lat": 51.50, "lon": -0.12},
        {"city": "Tokyo", "country": "Japan", "lat": 35.67, "lon": 139.65},
        {"city": "Sydney", "country": "Australia", "lat": -33.86, "lon": 151.20},
    ]
    city = random.choice(cities)
    return {
        "lat": city["lat"] + random.uniform(-1.0, 1.0),
        "lon": city["lon"] + random.uniform(-1.0, 1.0),
        "city": city["city"],
        "country": city["country"],
    }


async def _resolve_referrer_node(
    db: AsyncSession, referrer_code: Optional[str]
) -> Optional[str]:
    """Resolve a referrer_code (node or user level) to a node_uuid, or None."""
    if not referrer_code:
        return None
    referrer_stmt = select(models.HubNode).where(
        models.HubNode.node_referral_code == referrer_code
    )
    referrer_res = await db.execute(referrer_stmt)
    referrer_node = referrer_res.scalars().first()
    if referrer_node:
        return referrer_node.node_uuid

    user_stmt = select(models.User).where(models.User.referral_code == referrer_code)
    user_res = await db.execute(user_stmt)
    ref_user = user_res.scalars().first()
    if not ref_user:
        return None

    u_node_stmt = select(models.HubNode).where(
        models.HubNode.node_referral_code == ref_user.referral_code
    )
    u_node_res = await db.execute(u_node_stmt)
    u_node = u_node_res.scalars().first()
    return u_node.node_uuid if u_node else None


async def _bind_referrer_once(
    db: AsyncSession, node: models.HubNode, referrer_code: Optional[str]
) -> None:
    """
    One-time referrer binding with self/cycle protection.

    A node can be linked to a referrer exactly once. Rebinding to a different
    referrer is rejected, and referral cycles / self-referrals are forbidden.
    """
    if not referrer_code:
        return
    if node.node_referral_code and node.node_referral_code == referrer_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A node cannot refer itself.",
        )

    target_uuid = await _resolve_referrer_node(db, referrer_code)
    if not target_uuid:
        return  # unknown code: keep node unlinked (legacy behaviour)

    if target_uuid == node.node_uuid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A node cannot refer itself.",
        )

    if node.referrer_node_uuid:
        if node.referrer_node_uuid != target_uuid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Node is already linked to a referrer and cannot be re-linked.",
            )
        return  # already linked to the same referrer: idempotent

    # Walk up the referrer chain from the target to detect cycles
    # (shared guard also used by the local-node binding paths in config.py).
    if await crud.referrer_link_creates_cycle(db, node.node_uuid, target_uuid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Referral cycle detected.",
        )

    node.referrer_node_uuid = target_uuid

    # Check and grant referral achievements to the referrer user
    try:
        t_res = await db.execute(
            select(models.HubNode).where(models.HubNode.node_uuid == target_uuid)
        )
        target_obj = t_res.scalars().first()
        if target_obj and target_obj.node_referral_code:
            u_res = await db.execute(
                select(models.User).where(
                    models.User.referral_code == target_obj.node_referral_code
                )
            )
            referrer_user = u_res.scalars().first()
            if referrer_user:
                from .gamification import check_and_grant_mining_achievements

                await check_and_grant_mining_achievements(db, referrer_user.id)
    except Exception as ref_ach_exc:
        logger.warning(
            f"Failed to check achievements for referrer upon binding: {ref_ach_exc}"
        )


async def _upsert_server_config(
    db: AsyncSession, node_uuid: str, share_percent: float
) -> None:
    """Store/refresh the reward-share config of a mining server node."""
    if share_percent is None or not (0.0 <= share_percent <= 100.0):
        return
    stmt = select(models.HubServerConfig).where(
        models.HubServerConfig.node_uuid == node_uuid
    )
    res = await db.execute(stmt)
    cfg = res.scalars().first()
    if cfg:
        cfg.user_reward_share_percent = share_percent
    else:
        db.add(
            models.HubServerConfig(
                node_uuid=node_uuid,
                user_reward_share_percent=share_percent,
            )
        )


async def _verify_wallet_ownership(
    db: AsyncSession,
    node: Optional[models.HubNode],
    wallet_address: Optional[str],
    signature: Optional[str],
    message: Optional[str],
    purpose: str = OWNERSHIP_PURPOSE_BIND,
) -> bool:
    """
    Verifies a wallet ownership signature against the node's bound wallet and
    consumes it (single-use replay protection).

    For wallet-bound nodes the EVM wallet is the ownership credential: the node
    secret stored server-side is only a write-only telemetry credential. Without
    a valid wallet signature the node secret cannot rotate, a referrer cannot be
    bound and a wallet node cannot be created (prevents pre-registration hijack).

    A verified message is claimed exactly once via used_ownership_messages: a
    resubmission of the same signed blob is rejected even within its TTL. The
    claim lives in the current transaction — if the authorized state change is
    rolled back, the signature becomes usable again.
    """
    addr = (node.wallet_address if node else None) or wallet_address
    if not addr or not signature or not message:
        return False
    if not verify_ownership_signature(addr, signature, message, purpose=purpose):
        return False
    return await crud.claim_ownership_message(
        db,
        ownership_message_hash(message),
        int(time.time()) + OWNERSHIP_AUTH_TTL_SECONDS,
    )


# Serialises node registration within one hub process: two concurrent binds of
# the SAME node_uuid would otherwise both pass the existence check and race to
# INSERT (UNIQUE violation -> 500). Cross-process races are still covered by
# the unique constraint and converted to a 409 below.
_register_node_lock = asyncio.Lock()


@router.post("/nodes/register", status_code=status.HTTP_201_CREATED)
async def register_hub_node(
    node_in: schemas.HubNodeRegister,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    async with _register_node_lock:
        return await _register_hub_node_impl(node_in, request, db)


async def _register_hub_node_impl(
    node_in: schemas.HubNodeRegister,
    request: Request,
    db: AsyncSession,
):
    try:
        from sqlalchemy import update

        stmt = select(models.HubNode).where(
            models.HubNode.node_uuid == node_in.node_uuid
        )
        res = await db.execute(stmt)
        existing = res.scalars().first()

        secret_hash = hashlib.sha256(node_in.node_secret.encode()).hexdigest()
        ip = get_client_ip(request)

        # Operator proof via the current telemetry secret: whoever presents
        # the stored secret operates the node (a mismatched secret is
        # rejected below for existing nodes). This authorizes the
        # mining-server flag — but nothing else sensitive — so a plain
        # mining activation (no fresh wallet signature at hand) can still
        # promote its own server. Wallet/UID/referrer changes still require
        # a wallet ownership signature (allow_sensitive).
        secret_match = (
            existing is not None
            and bool(existing.secret_hash)
            and existing.secret_hash == secret_hash
        )

        geo = await geolocate_ip(ip)
        if not geo:
            geo = get_random_test_coordinates()

        import secrets

        wallet_addr = (node_in.wallet_address or "").strip().lower() or None
        allow_sensitive = True
        allow_referrer = True

        if existing:
            existing_wallet = (existing.wallet_address or "").strip().lower() or None
            if existing_wallet:
                # Wallet-bound node: the EVM wallet is the ownership credential and the
                # node secret is only a write-only telemetry credential. The wallet can
                # never be rebound to a different address.
                if wallet_addr and wallet_addr != existing_wallet:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Wallet address of a bound node cannot be changed.",
                    )
                owner_ok = await _verify_wallet_ownership(
                    db, existing, None, node_in.owner_signature, node_in.owner_message
                )
                if owner_ok:
                    # Full ownership update: rotate the telemetry secret.
                    existing.secret_hash = secret_hash
                else:
                    # Metadata-only update by the holder of the current telemetry secret.
                    if existing.secret_hash and existing.secret_hash != secret_hash:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Telemetry secret rotation requires a valid wallet ownership signature. Connect the wallet to update this node.",
                        )
                # Sensitive changes (referrer, mining flags) require wallet ownership.
                allow_sensitive = owner_ok
                # Allow initial referrer binding if the node has not yet been linked to any referrer.
                # Re-binding or altering an existing referrer link remains strictly forbidden.
                allow_referrer = owner_ok or (existing.referrer_node_uuid is None)
            elif wallet_addr:
                # Legacy node being claimed by a wallet: must prove wallet ownership so a
                # node that a user runs can't be claimed by an unrelated wallet.
                if not await _verify_wallet_ownership(
                    db,
                    None,
                    wallet_addr,
                    node_in.owner_signature,
                    node_in.owner_message,
                ):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Binding a wallet to an existing node requires a valid wallet ownership signature.",
                    )
                existing.wallet_address = wallet_addr
                existing.secret_hash = secret_hash
            else:
                # Legacy node without a wallet: the node secret remains the ownership
                # credential and is never overwritten by a different value, otherwise
                # anyone could hijack a node by re-registering its UUID.
                if existing.secret_hash:
                    if existing.secret_hash != secret_hash:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Node is already registered with a different secret. Provide the original node secret to update it.",
                        )
                else:
                    existing.secret_hash = secret_hash
            db_node = existing
        else:
            # virtual-* node UUIDs are reserved for platform-created virtual nodes and must
            # not be claimable via the public registration endpoint.
            if node_in.node_uuid.startswith("virtual-"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="virtual-* node UUIDs are reserved for platform virtual nodes.",
                )
            # A wallet-derived node requires proof of wallet ownership at creation,
            # otherwise an attacker could pre-register a victim's wallet address and
            # later hijack the resulting referral/reward records.
            if wallet_addr and not await _verify_wallet_ownership(
                db, None, wallet_addr, node_in.owner_signature, node_in.owner_message
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Creating a wallet node requires a valid wallet ownership signature.",
                )
            # Transfer-safe adoption: if no node matches by the (deterministic)
            # node_uuid but another node already carries this wallet address (e.g. a
            # node created by an older build under a random uuid), adopt it under the
            # deterministic uuid instead of creating a duplicate wallet node. The
            # owner signature was verified above, so only the wallet holder can do this.
            adopted = None
            if wallet_addr:
                adopt_stmt = select(models.HubNode).where(
                    models.HubNode.wallet_address == wallet_addr
                )
                adopt_res = await db.execute(adopt_stmt)
                adopted = adopt_res.scalars().first()

            # Fall back to adopting a legacy (pre-wallet) node owned by the same
            # account: one registered under a random uuid WITHOUT a wallet_address.
            # Without this the wallet would get a brand-new node with a fresh referral
            # code while all mining history (telemetry, ledger, total_mined, referral
            # links) stays orphaned on the old uuid.
            if not adopted and wallet_addr:
                owner_user_id = await _find_user_id_by_wallet(db, wallet_addr)
                if owner_user_id:
                    legacy_uuid = await _resolve_user_node(db, owner_user_id)
                    if legacy_uuid and legacy_uuid != node_in.node_uuid:
                        legacy_res = await db.execute(
                            select(models.HubNode).where(
                                models.HubNode.node_uuid == legacy_uuid
                            )
                        )
                        legacy = legacy_res.scalars().first()
                        if legacy and not (legacy.wallet_address or "").strip():
                            adopted = legacy

            if adopted:
                adopted_old_uuid = adopted.node_uuid
                if adopted_old_uuid == node_in.node_uuid:
                    # Already at the deterministic uuid: just rotate the telemetry secret.
                    db_node = adopted
                    db_node.secret_hash = secret_hash
                else:
                    # Adopt FK-safely: create the deterministic node as a copy of the
                    # legacy node, re-key the mining history and referral links onto it,
                    # then drop the legacy row. (An in-place uuid rename would violate
                    # FK constraints on telemetry / ledger / server-config child rows.)
                    adopted_ref = adopted.node_referral_code
                    adopted.node_referral_code = None
                    adopted.wallet_address = None
                    await db.flush()
                    db_node = models.HubNode(
                        node_uuid=node_in.node_uuid,
                        name=adopted.name,
                        secret_hash=secret_hash,
                        node_referral_code=adopted_ref,
                        referrer_node_uuid=adopted.referrer_node_uuid,
                        total_mined=adopted.total_mined or 0.0,
                        has_welcome_bonus=adopted.has_welcome_bonus or False,
                        weex_uid=adopted.weex_uid,
                        okx_uid=getattr(adopted, "okx_uid", None),
                        bitget_uid=getattr(adopted, "bitget_uid", None),
                        wallet_address=wallet_addr or adopted.wallet_address,
                        is_operator=adopted.is_operator or False,
                        is_mining_server=adopted.is_mining_server or False,
                    )
                    db.add(db_node)
                    await db.flush()
                    # Re-point any referrer links that referenced the old uuid so the
                    # adopted node keeps its downstream referral structure intact.
                    await db.execute(
                        update(models.HubNode)
                        .where(models.HubNode.referrer_node_uuid == adopted_old_uuid)
                        .values(referrer_node_uuid=node_in.node_uuid)
                    )
                    # Re-key the mining history so telemetry and ledger entries follow
                    # the adopted node to its deterministic uuid instead of staying
                    # orphaned on the legacy uuid.
                    await db.execute(
                        update(models.HubTelemetryReport)
                        .where(models.HubTelemetryReport.node_uuid == adopted_old_uuid)
                        .values(node_uuid=node_in.node_uuid)
                    )
                    # Re-point per-server commission history too: reports mined
                    # THROUGH the adopted (mining-server) node must keep paying
                    # it at its new uuid. Without this, deleting the legacy row
                    # violates the source_node_uuid FK on PostgreSQL and aborts
                    # the whole registration.
                    await db.execute(
                        update(models.HubTelemetryReport)
                        .where(
                            models.HubTelemetryReport.source_node_uuid
                            == adopted_old_uuid
                        )
                        .values(source_node_uuid=node_in.node_uuid)
                    )
                    await db.execute(
                        update(models.MiningLedger)
                        .where(models.MiningLedger.node_uuid == adopted_old_uuid)
                        .values(node_uuid=node_in.node_uuid)
                    )
                    await db.execute(
                        update(models.HubServerConfig)
                        .where(models.HubServerConfig.node_uuid == adopted_old_uuid)
                        .values(node_uuid=node_in.node_uuid)
                    )
                    await db.delete(adopted)
            else:
                db_node = models.HubNode(
                    node_uuid=node_in.node_uuid,
                    name=node_in.name,
                    secret_hash=secret_hash,
                    ip_address=ip,
                    latitude=geo["lat"],
                    longitude=geo["lon"],
                    city=geo["city"],
                    country=geo["country"],
                    version=node_in.version or "1.0.0",
                    last_ping=datetime.now(timezone.utc),
                    latency_ms=0.0,
                    is_banned=False,
                    weex_uid=node_in.weex_uid,
                    bybit_uid=node_in.bybit_uid,
                    okx_uid=node_in.okx_uid,
                    bitget_uid=node_in.bitget_uid,
                    public_domain=node_in.public_domain,
                    wallet_address=wallet_addr,
                )
                db.add(db_node)

        db_node.name = node_in.name
        db_node.ip_address = ip
        db_node.latitude = geo["lat"]
        db_node.longitude = geo["lon"]
        db_node.city = geo["city"]
        db_node.country = geo["country"]
        db_node.version = node_in.version or "1.0.0"
        db_node.last_ping = datetime.now(timezone.utc)
        if node_in.weex_uid:
            db_node.weex_uid = node_in.weex_uid
        if node_in.okx_uid:
            db_node.okx_uid = node_in.okx_uid
        if node_in.bitget_uid:
            db_node.bitget_uid = node_in.bitget_uid
        if node_in.public_domain:
            db_node.public_domain = node_in.public_domain

        if not db_node.node_referral_code:
            db_node.node_referral_code = f"DSN-REF-{node_in.node_uuid[:6].upper()}-{secrets.token_hex(3)[:4].upper()}"

        if node_in.is_mining_server and (allow_sensitive or secret_match):
            db_node.is_mining_server = True
        elif node_in.is_mining_server and not db_node.is_mining_server:
            # Loud instead of silent: this exact drop stranded nodes with
            # "registered but never a mining server" (telemetry then fails
            # the source-server gate). Operators see it in hub logs.
            logger.warning(
                f"is_mining_server NOT applied for node {node_in.node_uuid}: "
                "neither a wallet ownership signature nor the current node "
                "secret was presented. Re-run mining activation from the "
                "server or sign the wallet again."
            )

        # Binding/changing the Bybit UID is an ownership-sensitive operation:
        # it anchors broker verification to a specific exchange account, so it
        # requires a valid wallet ownership signature (allow_sensitive).
        if allow_sensitive and node_in.bybit_uid:
            db_node.bybit_uid = node_in.bybit_uid

        if allow_referrer:
            ref_code = node_in.referrer_code
            if not ref_code and not db_node.referrer_node_uuid:
                # Platform-chain fallback: when the activation payload carries
                # no explicit referrer code (e.g. re-activation after a reset),
                # derive the referrer from the wallet owner's platform
                # referral relationship instead of silently leaving the node
                # unlinked (which zeroes the inviter's referral bonus).
                owner_id = await _resolve_wallet_node_owner(db, db_node.node_uuid)
                if owner_id:
                    owner = (
                        (
                            await db.execute(
                                select(models.User).where(models.User.id == owner_id)
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if owner and owner.referred_by_user_id:
                        inviter = (
                            (
                                await db.execute(
                                    select(models.User).where(
                                        models.User.id == owner.referred_by_user_id
                                    )
                                )
                            )
                            .scalars()
                            .first()
                        )
                        if inviter and inviter.referral_code:
                            # Skip if this code resolves back to THIS node
                            # (self-referral would abort registration inside
                            # _bind_referrer_once with a 400).
                            target_node = await _resolve_referrer_node(
                                db, inviter.referral_code
                            )
                            if target_node and target_node != db_node.node_uuid:
                                ref_code = inviter.referral_code

            if ref_code:
                await _bind_referrer_once(db, db_node, ref_code)

        # The reward-share percentage only affects the node's own commission and is
        # also carried by ping (which has no owner signature), so it stays ungated.
        if node_in.user_reward_share_percent is not None:
            await _upsert_server_config(
                db, db_node.node_uuid, node_in.user_reward_share_percent
            )

        if node_in.public_plans is not None:
            db_node.public_plans = node_in.public_plans

        try:
            await db.commit()
        except IntegrityError as ie:
            await db.rollback()
            logger.warning(
                f"Concurrent registration race for node {node_in.node_uuid}: {ie}"
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Concurrent registration detected. Retry with current state.",
            )
        return {
            "status": "success",
            "message": "Node registered successfully",
            "node_referral_code": db_node.node_referral_code,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering hub node: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register node.",
        )


@router.post("/nodes/revoke-telemetry", status_code=status.HTTP_200_OK)
async def revoke_node_telemetry(
    payload: schemas.HubNodeRevokeTelemetry,
    db: AsyncSession = Depends(get_db),
):
    """
    Revokes the telemetry credential of a wallet-bound node.

    Only the wallet owner can revoke. After revocation the node secret is cleared
    and the node can no longer submit telemetry until the owner re-keys it through
    a wallet-signed registration.
    """
    node_uuid = (payload.node_uuid or "").strip()
    if not node_uuid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing node_uuid.",
        )
    stmt = select(models.HubNode).where(models.HubNode.node_uuid == node_uuid)
    res = await db.execute(stmt)
    node = res.scalars().first()
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Node not found.",
        )
    if not node.wallet_address:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only wallet-bound nodes support telemetry revocation.",
        )
    if not await _verify_wallet_ownership(
        db,
        node,
        None,
        payload.owner_signature,
        payload.owner_message,
        purpose=OWNERSHIP_PURPOSE_REVOKE,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid wallet ownership signature.",
        )
    node.secret_hash = ""
    await db.commit()
    return {
        "status": "success",
        "message": "Node telemetry revoked. Re-register with a wallet signature to restore.",
    }


@router.post("/nodes/ping", status_code=status.HTTP_200_OK)
async def ping_hub_node(
    ping_in: schemas.HubNodePing,
    request: Request,
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    db: AsyncSession = Depends(get_db),
):
    if not x_node_uuid or not x_node_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing node credentials headers.",
        )

    try:
        stmt = select(models.HubNode).where(models.HubNode.node_uuid == x_node_uuid)
        res = await db.execute(stmt)
        node = res.scalars().first()

        if not node:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Node not registered."
            )

        secret_hash = hashlib.sha256(x_node_secret.encode()).hexdigest()
        if node.secret_hash != secret_hash:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid node credentials.",
            )

        if node.is_banned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Node is banned."
            )

        node.last_ping = datetime.now(timezone.utc)
        node.latency_ms = ping_in.latency_ms
        if ping_in.version:
            node.version = ping_in.version
        if ping_in.public_domain:
            node.public_domain = ping_in.public_domain

        if ping_in.user_reward_share_percent is not None:
            await _upsert_server_config(
                db, node.node_uuid, ping_in.user_reward_share_percent
            )

        if ping_in.public_plans is not None:
            node.public_plans = ping_in.public_plans

        if ping_in.referrer_code and not node.referrer_node_uuid:
            try:
                await _bind_referrer_once(db, node, ping_in.referrer_code)
            except Exception as ref_err:
                logger.warning(
                    f"Could not bind referrer {ping_in.referrer_code} on ping for node {node.node_uuid}: {ref_err}"
                )

        # Auto-update IP and geolocation if server IP changed or coords missing
        client_ip = get_client_ip(request)
        if client_ip and (client_ip != node.ip_address or node.latitude is None):
            geo = await geolocate_ip(client_ip)
            if geo:
                node.ip_address = client_ip
                node.latitude = geo["lat"]
                node.longitude = geo["lon"]
                node.city = geo["city"]
                node.country = geo["country"]

        await db.commit()
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing heartbeat ping: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process heartbeat.",
        )


@router.get("/nodes", response_model=List[schemas.HubNodeResponse])
async def get_active_nodes(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        stmt = select(models.HubNode).where(
            models.HubNode.last_ping >= cutoff,
            models.HubNode.is_banned.is_(False),
            models.HubNode.wallet_address.is_(None),
        )
        res = await db.execute(stmt)
        nodes = res.scalars().all()

        # Fetch server configs for reward share
        cfg_stmt = select(models.HubServerConfig)
        cfg_res = await db.execute(cfg_stmt)
        server_configs = {
            c.node_uuid: c.user_reward_share_percent for c in cfg_res.scalars().all()
        }

        # Bound wallets / active miners count per node
        from sqlalchemy import func

        # Bound wallets per node (via referrer / host node uuid)
        node_wallets_stmt = (
            select(
                models.HubNode.referrer_node_uuid,
                func.count(func.distinct(models.HubNode.wallet_address)),
            )
            .where(
                models.HubNode.wallet_address.is_not(None),
                models.HubNode.wallet_address != "",
                models.HubNode.referrer_node_uuid.is_not(None),
            )
            .group_by(models.HubNode.referrer_node_uuid)
        )
        node_wallets_res = await db.execute(node_wallets_stmt)
        node_wallets_map = {
            row[0]: int(row[1] or 0) for row in node_wallets_res.all() if row[0]
        }

        # Bound wallets that submitted telemetry through source_node_uuid
        telemetry_wallets_stmt = (
            select(
                models.HubTelemetryReport.source_node_uuid,
                func.count(func.distinct(models.HubNode.wallet_address)),
            )
            .join(
                models.HubNode,
                models.HubTelemetryReport.node_uuid == models.HubNode.node_uuid,
            )
            .where(
                models.HubNode.wallet_address.is_not(None),
                models.HubNode.wallet_address != "",
            )
            .group_by(models.HubTelemetryReport.source_node_uuid)
        )
        telemetry_wallets_res = await db.execute(telemetry_wallets_stmt)
        telemetry_wallets_map = {
            row[0]: int(row[1] or 0) for row in telemetry_wallets_res.all() if row[0]
        }

        # Total mined tokens from MiningLedger per node (fallback for accumulated balances)
        ledger_stmt = select(
            models.MiningLedger.node_uuid,
            func.sum(models.MiningLedger.total_reward),
        ).group_by(models.MiningLedger.node_uuid)
        ledger_res = await db.execute(ledger_stmt)
        ledger_mined_map = {
            row[0]: float(row[1] or 0.0) for row in ledger_res.all() if row[0]
        }

        # Resolve server total mined for Central Master Hub across all miners on this server
        all_mined_stmt = select(func.sum(models.HubNode.total_mined))
        all_mined_res = await db.execute(all_mined_stmt)
        master_mined = float(all_mined_res.scalar() or 0.0)
        if master_mined == 0.0:
            ledger_total_stmt = select(func.sum(models.MiningLedger.total_reward))
            ledger_total_res = await db.execute(ledger_total_stmt)
            master_mined = float(ledger_total_res.scalar() or 0.0)

        # Collect all unique bound wallets across the platform
        all_wallets_stmt = select(models.HubNode.wallet_address).where(
            models.HubNode.wallet_address.is_not(None),
            models.HubNode.wallet_address != "",
        )
        all_wallets_res = await db.execute(all_wallets_stmt)
        bound_wallets_set = {
            w.strip().lower()
            for (w,) in all_wallets_res.all()
            if w and isinstance(w, str) and w.strip()
        }

        # Also inspect AppConfig.exchange_settings as fallback for any locally bound wallets
        try:
            app_cfg_stmt = select(models.AppConfig.exchange_settings).where(
                models.AppConfig.exchange_settings.is_not(None)
            )
            app_cfg_res = await db.execute(app_cfg_stmt)
            for (s,) in app_cfg_res.all():
                if not isinstance(s, dict):
                    continue
                w = (
                    (s.get("bybit") or {}).get("wallet_address")
                    or (s.get("okx") or {}).get("wallet_address")
                    or (s.get("weex") or {}).get("wallet_address")
                    or (s.get("binance") or {}).get("wallet_address")
                    or s.get("wallet_address")
                )
                if w and isinstance(w, str) and w.strip():
                    bound_wallets_set.add(w.strip().lower())
        except Exception as ex:
            logger.debug(f"Failed to extract wallets from AppConfig: {ex}")

        # Exact count of bound wallets on master hub (no artificial fallback to 1)
        master_active_miners = len(bound_wallets_set)

        response_nodes = []

        master_geo = await get_master_hub_geo(request)
        master_domain = os.getenv("PUBLIC_DOMAIN") or "app.depthsight.pro"
        await plans_config.load_from_db(db)
        master_plans = plans_config.get_full_config().get("plans", {})

        # Resolve Central Master Hub reward share from NodeMiningConfig (id=1)
        node_cfg_res = await db.execute(
            select(models.NodeMiningConfig).where(models.NodeMiningConfig.id == 1)
        )
        node_cfg = node_cfg_res.scalar_one_or_none()
        master_reward_share = 75.0
        if node_cfg is not None and node_cfg.user_reward_share_percent is not None:
            master_reward_share = float(node_cfg.user_reward_share_percent)

        response_nodes.append(
            schemas.HubNodeResponse(
                name="Central Master Hub",
                latitude=master_geo["lat"],
                longitude=master_geo["lon"],
                city=master_geo["city"],
                country=master_geo["country"],
                latency_ms=0.0,
                version=APP_VERSION,
                is_master=True,
                user_reward_share_percent=master_reward_share,
                public_domain=master_domain,
                uptime_percent=99.99,
                active_miners=master_active_miners,
                total_mined=master_mined,
                is_mining_server=True,
                created_at=datetime(2025, 6, 1, tzinfo=timezone.utc).isoformat(),
                public_plans=master_plans,
            )
        )

        for n in nodes:
            # Simple uptime estimate: 99.5% if currently online
            last_ping_utc = (
                n.last_ping.replace(tzinfo=timezone.utc)
                if (n.last_ping and n.last_ping.tzinfo is None)
                else n.last_ping
            )
            uptime = 99.5 if last_ping_utc and last_ping_utc >= cutoff else 95.0
            created_str = n.created_at.isoformat() if n.created_at else None

            # Calculate total mined & bound wallets per node (no artificial fallback to 1)
            node_mined = n.total_mined or ledger_mined_map.get(n.node_uuid, 0.0)
            node_miners = max(
                node_wallets_map.get(n.node_uuid, 0),
                telemetry_wallets_map.get(n.node_uuid, 0),
            )

            response_nodes.append(
                schemas.HubNodeResponse(
                    name=n.name,
                    latitude=n.latitude,
                    longitude=n.longitude,
                    city=n.city,
                    country=n.country,
                    latency_ms=n.latency_ms,
                    version=n.version or "1.0.0",
                    is_master=False,
                    user_reward_share_percent=server_configs.get(n.node_uuid, 75.0),
                    public_domain=n.public_domain,
                    uptime_percent=uptime,
                    active_miners=node_miners,
                    total_mined=node_mined,
                    is_mining_server=n.is_mining_server,
                    created_at=created_str,
                    public_plans=n.public_plans,
                )
            )

        return response_nodes
    except Exception as e:
        logger.error(f"Error retrieving active nodes: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve network status.",
        )


async def _verify_node_credentials(
    db: AsyncSession,
    x_node_uuid: Optional[str],
    x_node_secret: Optional[str],
) -> models.HubNode:
    if not x_node_uuid or not x_node_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing node credentials headers.",
        )

    stmt = select(models.HubNode).where(models.HubNode.node_uuid == x_node_uuid)
    res = await db.execute(stmt)
    node = res.scalars().first()

    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not registered."
        )

    if node.is_banned:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Node is banned."
        )

    secret_hash = hashlib.sha256(x_node_secret.encode()).hexdigest()
    # An empty secret_hash means the telemetry credential was revoked (or never
    # provisioned). It must NEVER be auto-assigned here: anyone who knows only
    # the node_uuid could otherwise hijack the node by presenting an arbitrary
    # secret. Recovery goes through a wallet-signed registration instead.
    if not node.secret_hash or node.secret_hash != secret_hash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid node credentials.",
        )

    return node


@router.get("/mining/config", response_model=schemas.MiningConfigPublic)
async def get_mining_config(db: AsyncSession = Depends(get_db)):
    cfg = await _get_active_mining_config(db)
    return schemas.MiningConfigPublic(
        is_mining_enabled=cfg.is_mining_enabled,
        eligible_exchanges=cfg.eligible_exchanges,
        min_trade_duration_sec=cfg.min_trade_duration_sec,
        min_price_movement_percent=cfg.min_price_movement_percent,
        quality_gate_operator=getattr(cfg, "quality_gate_operator", "AND") or "AND",
        referral_mining_boost=cfg.referral_mining_boost,
        daily_emission_base=cfg.daily_emission_base,
        rebate_rates=cfg.rebate_rates or {},
        exchange_multipliers=getattr(cfg, "exchange_multipliers", {}) or {},
    )


@router.post("/mining/config", status_code=status.HTTP_200_OK)
async def update_mining_config(
    payload: schemas.MiningConfigUpdate,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    admin_key = None
    is_authorized = False

    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            is_authorized = True
        else:
            # Check if token belongs to an admin user
            try:
                from .auth import get_current_user_from_token

                user = await get_current_user_from_token(admin_key, db)
                if user and user.role == "admin":
                    is_authorized = True
            except Exception:
                pass

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to configure mining settings.",
        )

    cfg = await _get_active_mining_config(db)

    update_data = payload.model_dump(exclude_unset=True)
    for field, val in update_data.items():
        setattr(cfg, field, val)

    await db.commit()
    await db.refresh(cfg)
    return {
        "status": "success",
        "message": "Mining configuration updated successfully.",
    }


@router.get("/mining/status", response_model=schemas.MiningStatusResponse)
async def get_mining_status(
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    db: AsyncSession = Depends(get_db),
):
    node = await _verify_node_credentials(db, x_node_uuid, x_node_secret)
    cfg = await _get_active_mining_config(db)

    from datetime import timezone
    import datetime as dt
    from sqlalchemy.sql import func

    today = dt.datetime.now(timezone.utc).date()

    # 1. Emission calculation with halving support
    launch_date = cfg.launch_date
    if not launch_date:
        earliest_epoch = await db.scalar(
            select(func.min(models.MiningEpoch.epoch_date))
        )
        launch_date = earliest_epoch or today

    days_since_launch = max((today - launch_date).days, 0)
    current_epoch_number = days_since_launch + 1
    halvings = days_since_launch // cfg.halving_interval_days
    daily_emission = cfg.daily_emission_base / (2**halvings)

    # 2. Today's total estimated rebates across all eligible trades
    today_start = dt.datetime.combine(today, dt.time.min, tzinfo=timezone.utc)
    stmt_rebates = select(
        func.sum(models.HubTelemetryReport.estimated_rebate_usdt)
    ).where(
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_rebates = await db.execute(stmt_rebates)
    epoch_total_rebates = float(res_rebates.scalar() or 0.0)

    # 3. Participating nodes today
    stmt_nodes = select(
        func.count(func.distinct(models.HubTelemetryReport.node_uuid))
    ).where(
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_nodes = await db.execute(stmt_nodes)
    participating_nodes = int(res_nodes.scalar() or 0)

    # 4. Your total mined (sum of ledger)
    stmt_total_mined = select(func.sum(models.MiningLedger.total_reward)).where(
        models.MiningLedger.node_uuid == node.node_uuid
    )
    res_total_mined = await db.execute(stmt_total_mined)
    ledger_mined = float(res_total_mined.scalar() or 0.0)
    your_total_mined = max(ledger_mined, float(node.total_mined or 0.0))

    # 4a. Total distributed coins across all epochs for all nodes
    stmt_all_ledger = select(func.sum(models.MiningLedger.total_reward))
    res_all_ledger = await db.execute(stmt_all_ledger)
    ledger_all_distributed = float(res_all_ledger.scalar() or 0.0)

    stmt_all_nodes = select(func.sum(models.HubNode.total_mined))
    res_all_nodes = await db.execute(stmt_all_nodes)
    nodes_all_distributed = float(res_all_nodes.scalar() or 0.0)

    total_distributed = max(ledger_all_distributed, nodes_all_distributed)

    # 4b. Volume stats for the node (used by local nodes to mirror hub display)
    stmt_vol = select(func.sum(models.HubTelemetryReport.trade_volume_usdt)).where(
        models.HubTelemetryReport.node_uuid == node.node_uuid,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_vol = await db.execute(stmt_vol)
    your_total_volume = float(res_vol.scalar() or 0.0)

    stmt_daily_vol = select(
        func.sum(models.HubTelemetryReport.trade_volume_usdt)
    ).where(
        models.HubTelemetryReport.node_uuid == node.node_uuid,
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_daily_vol = await db.execute(stmt_daily_vol)
    your_daily_volume = float(res_daily_vol.scalar() or 0.0)

    stmt_server_vol = select(
        func.sum(models.HubTelemetryReport.trade_volume_usdt)
    ).where(models.HubTelemetryReport.is_mining_eligible.is_(True))
    res_server_vol = await db.execute(stmt_server_vol)
    server_total_volume = float(res_server_vol.scalar() or 0.0)

    stmt_server_daily_vol = select(
        func.sum(models.HubTelemetryReport.trade_volume_usdt)
    ).where(
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_server_daily_vol = await db.execute(stmt_server_daily_vol)
    server_daily_volume = float(res_server_daily_vol.scalar() or 0.0)

    stmt_epoch_rebates = select(
        func.sum(models.HubTelemetryReport.estimated_rebate_usdt)
    ).where(
        models.HubTelemetryReport.node_uuid == node.node_uuid,
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_epoch_rebates = await db.execute(stmt_epoch_rebates)
    your_epoch_rebates = float(res_epoch_rebates.scalar() or 0.0)

    stmt_ledger_rebates = select(func.sum(models.MiningLedger.total_rebate_usdt)).where(
        models.MiningLedger.node_uuid == node.node_uuid
    )
    res_ledger_rebates = await db.execute(stmt_ledger_rebates)
    ledger_rebates = float(res_ledger_rebates.scalar() or 0.0)

    stmt_all_reports_rebates = select(
        func.sum(models.HubTelemetryReport.estimated_rebate_usdt)
    ).where(
        models.HubTelemetryReport.node_uuid == node.node_uuid,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    res_all_reports = await db.execute(stmt_all_reports_rebates)
    all_reports_rebate = float(res_all_reports.scalar() or 0.0)

    your_cumulative_rebates = max(
        ledger_rebates + your_epoch_rebates, all_reports_rebate
    )

    # Daily volume percentage: user's trade volume today / total trade volume today
    your_volume_share = (
        your_daily_volume / server_daily_volume if server_daily_volume > 0.0 else 0.0
    )

    # 5. Live estimate of expected daily reward for today
    today_reports_stmt = select(models.HubTelemetryReport).where(
        models.HubTelemetryReport.created_at >= today_start,
        models.HubTelemetryReport.is_mining_eligible.is_(True),
    )
    today_reports_res = await db.execute(today_reports_stmt)
    today_reports = today_reports_res.scalars().all()

    your_epoch_reward = await estimate_live_epoch_reward(
        db, cfg, daily_emission, node.node_uuid, today_reports
    )

    ref_ref_code = None
    if node.referrer_node_uuid:
        r_node_res = await db.execute(
            select(models.HubNode.node_referral_code).where(
                models.HubNode.node_uuid == node.referrer_node_uuid
            )
        )
        ref_ref_code = r_node_res.scalar()

    # 6. Daily history (past 14 days from MiningLedger + today's in-progress epoch)
    start_history_date = today - dt.timedelta(days=13)
    stmt_history = (
        select(models.MiningLedger)
        .where(
            models.MiningLedger.node_uuid == node.node_uuid,
            models.MiningLedger.epoch_date >= start_history_date,
        )
        .order_by(models.MiningLedger.epoch_date.asc())
    )
    res_history = await db.execute(stmt_history)
    ledger_history_map = {row.epoch_date: row for row in res_history.scalars().all()}

    today_node_trades = len([r for r in today_reports if r.node_uuid == node.node_uuid])
    daily_history = []
    for i in range(14):
        cur_date = start_history_date + dt.timedelta(days=i)
        if cur_date == today:
            daily_history.append(
                schemas.MiningDailyHistoryItem(
                    date=cur_date.isoformat(),
                    reward=round(your_epoch_reward, 2),
                    rebates=round(your_epoch_rebates, 2),
                    trades_count=today_node_trades,
                )
            )
        else:
            lh = ledger_history_map.get(cur_date)
            daily_history.append(
                schemas.MiningDailyHistoryItem(
                    date=cur_date.isoformat(),
                    reward=round(float(lh.total_reward), 2) if lh else 0.0,
                    rebates=round(float(lh.total_rebate_usdt), 2) if lh else 0.0,
                    trades_count=int(lh.verified_trades_count) if lh else 0,
                )
            )

    # 7. Check Genesis NFT Pass status on Arbitrum One
    from api.nft_verifier import verify_wallet_nft

    nft_info = {}
    if getattr(node, "wallet_address", None):
        try:
            nft_info = await verify_wallet_nft(node.wallet_address)
        except Exception as e:
            logger.warning(f"[NFT] Failed to verify wallet {node.wallet_address}: {e}")

    return schemas.MiningStatusResponse(
        is_mining_enabled=cfg.is_mining_enabled,
        eligible_exchanges=cfg.eligible_exchanges,
        rebate_rates=cfg.rebate_rates or {},
        exchange_multipliers=getattr(cfg, "exchange_multipliers", {}) or {},
        current_epoch_date=today.isoformat(),
        daily_emission=daily_emission,
        your_total_mined=your_total_mined,
        your_epoch_reward=your_epoch_reward,
        epoch_total_rebates=epoch_total_rebates,
        participating_nodes=participating_nodes,
        node_referral_code=node.node_referral_code,
        referrer_node_uuid=node.referrer_node_uuid,
        referrer_referral_code=ref_ref_code,
        has_welcome_bonus=node.has_welcome_bonus,
        total_operator_fee_collected=cfg.total_operator_fee_collected or 0.0,
        your_total_volume=your_total_volume,
        server_total_volume=server_total_volume,
        your_daily_volume=your_daily_volume,
        server_daily_volume=server_daily_volume,
        your_epoch_rebates=your_epoch_rebates,
        your_cumulative_rebates=your_cumulative_rebates,
        your_volume_share=your_volume_share,
        total_distributed=total_distributed,
        server_total_mined=total_distributed,
        daily_history=daily_history,
        epoch_number=current_epoch_number,
        launch_date=launch_date.isoformat() if launch_date else None,
        nft_pass_type=nft_info.get("pass_type"),
        nft_multiplier_bonus=float(nft_info.get("bonus_multiplier", 0.0)),
        nft_token_id=nft_info.get("token_id"),
        nft_contract_address=nft_info.get("contract"),
        nft_name=nft_info.get("name"),
    )


async def get_mining_referrals_impl(
    db: AsyncSession,
    authorization: Optional[str] = None,
    x_node_uuid: Optional[str] = None,
    current_user_obj: Optional[models.User] = None,
) -> schemas.MiningReferralsResponse:
    try:
        if (
            not current_user_obj
            and authorization
            and authorization.startswith("Bearer ")
        ):
            token = authorization.split(" ")[1]
            try:
                from .auth import get_current_user_from_token

                current_user_obj = await get_current_user_from_token(token, db)
            except Exception as auth_err:
                logger.warning(f"Error extracting user in referrals: {auth_err}")

        from sqlalchemy import func

        # 1. Fetch User-level referrals
        ref_users = []
        if current_user_obj:
            stmt_user_refs = select(models.User).where(
                models.User.referred_by_user_id == current_user_obj.id
            )
            res_u_refs = await db.execute(stmt_user_refs)
            ref_users = res_u_refs.scalars().all()

        # 2. Fetch Node-level referrals
        ref_nodes = []
        possible_node_uuids = []
        if x_node_uuid:
            possible_node_uuids.append(x_node_uuid)

        if current_user_obj:
            if current_user_obj.referral_code:
                stmt_u_node = select(models.HubNode.node_uuid).where(
                    models.HubNode.node_referral_code == current_user_obj.referral_code
                )
                res_u_node = await db.execute(stmt_u_node)
                for nu in res_u_node.scalars().all():
                    if nu not in possible_node_uuids:
                        possible_node_uuids.append(nu)

            config = await crud.get_config_model(db, current_user_obj.id)
            if config and config.exchange_settings:
                from bot_module.node_identity import iter_identity_sections

                settings = dict(config.exchange_settings)
                for _section_name, d in iter_identity_sections(settings):
                    if isinstance(d, dict):
                        w_uuid = d.get("mining_node_uuid")
                        if w_uuid and w_uuid not in possible_node_uuids:
                            possible_node_uuids.append(w_uuid)
                        w_addr = d.get("wallet_address")
                        if w_addr:
                            import uuid as _uuid

                            w_node_uuid = str(
                                _uuid.uuid5(
                                    _uuid.NAMESPACE_DNS, f"evm:{w_addr.lower()}"
                                )
                            )
                            if w_node_uuid not in possible_node_uuids:
                                possible_node_uuids.append(w_node_uuid)

        if possible_node_uuids:
            stmt_node_refs = select(models.HubNode).where(
                models.HubNode.referrer_node_uuid.in_(possible_node_uuids)
            )
            res_node_refs = await db.execute(stmt_node_refs)
            ref_nodes = res_node_refs.scalars().all()

        seen_ids = set()
        items = []
        total_volume_sum = 0.0
        active_count = 0
        now_utc = datetime.now(timezone.utc)

        # Exact all-time referral bonus earned by MY nodes (computed ONCE):
        # the epoch processor credits it to the referrer's ledgers as an
        # aggregate, with no per-referral breakdown stored.
        exact_total_bonus = 0.0
        if possible_node_uuids:
            stmt_total_bonus = select(
                func.sum(models.MiningLedger.referral_bonus)
            ).where(models.MiningLedger.node_uuid.in_(possible_node_uuids))
            res_total_bonus = await db.execute(stmt_total_bonus)
            exact_total_bonus = float(res_total_bonus.scalar() or 0.0)

        # Per-row attribution weights: each referral's share of the exact
        # total, proportional to its own ledger base rewards (the base that
        # minted the 10% cut each epoch). Only node-linked rows generate a
        # bonus — an invite without the node-level link earns nothing.
        # Rows are collected first so weights are known before rendering.
        referral_base_sums: Dict[str, float] = {}
        ref_row_uuids: List[str] = []
        for u in ref_users:
            if u.referral_code:
                _nres = await db.execute(
                    select(models.HubNode.node_uuid).where(
                        models.HubNode.node_referral_code == u.referral_code
                    )
                )
                _nuuid = _nres.scalars().first()
                if _nuuid and _nuuid not in ref_row_uuids:
                    ref_row_uuids.append(_nuuid)
        for _rn in ref_nodes:
            if _rn.node_uuid not in ref_row_uuids:
                ref_row_uuids.append(_rn.node_uuid)
        if ref_row_uuids:
            base_res = await db.execute(
                select(
                    models.MiningLedger.node_uuid,
                    func.sum(models.MiningLedger.base_reward),
                )
                .where(models.MiningLedger.node_uuid.in_(ref_row_uuids))
                .group_by(models.MiningLedger.node_uuid)
            )
            for _buuid, _bsum in base_res.all():
                referral_base_sums[str(_buuid)] = float(_bsum or 0.0)
            link_res = await db.execute(
                select(
                    models.HubNode.node_uuid, models.HubNode.referrer_node_uuid
                ).where(models.HubNode.node_uuid.in_(ref_row_uuids))
            )
            linked_by_uuid: Dict[str, bool] = {}
            for _luuid, _ref in link_res.all():
                linked_by_uuid[str(_luuid)] = bool(_ref and _ref in possible_node_uuids)
            linked_weight_total = sum(
                referral_base_sums.get(_wu, 0.0)
                for _wu, _linked in linked_by_uuid.items()
                if _linked
            )
        else:
            linked_by_uuid = {}
            linked_weight_total = 0.0

        def _row_bonus(_node_uuid: Optional[str]) -> float:
            if (
                not _node_uuid
                or not linked_by_uuid.get(str(_node_uuid), False)
                or linked_weight_total <= 0
            ):
                return 0.0
            return (
                exact_total_bonus
                * referral_base_sums.get(str(_node_uuid), 0.0)
                / linked_weight_total
            )

        # Process Referred Users
        for u in ref_users:
            seen_ids.add(str(u.id))
            user_display_name = u.username or (
                u.email.split("@")[0] if u.email else f"User-{u.id}"
            )

            stmt_user_hub_node = select(models.HubNode).where(
                models.HubNode.node_referral_code == u.referral_code
            )
            res_user_hub_node = await db.execute(stmt_user_hub_node)
            u_hub_node = res_user_hub_node.scalars().first()

            vol = 0.0
            mined_depth = 0.0
            bonus = 0.0
            has_welcome = False
            is_active = False

            if u_hub_node:
                seen_ids.add(u_hub_node.node_uuid)
                mined_depth = u_hub_node.total_mined or 0.0
                has_welcome = u_hub_node.has_welcome_bonus

                stmt_vol = select(
                    func.sum(models.HubTelemetryReport.trade_volume_usdt)
                ).where(
                    models.HubTelemetryReport.node_uuid == u_hub_node.node_uuid,
                    # Mirror the invitee's own "Your Total Volume" semantics:
                    # count only gate-passing (mining-eligible) trades.
                    models.HubTelemetryReport.is_mining_eligible.is_(True),
                )
                res_vol = await db.execute(stmt_vol)
                vol = float(res_vol.scalar() or 0.0)

                # Per-referral share of the exact total bonus (see above):
                # zero when this row did not mint anything.
                bonus = _row_bonus(u_hub_node.node_uuid)

                stmt_cfg = select(models.AppConfig.is_mining_enabled).where(
                    models.AppConfig.user_id == u.id
                )
                res_cfg = await db.execute(stmt_cfg)
                is_mining_enabled = res_cfg.scalar() or False
                if is_mining_enabled:
                    is_active = True
                elif u_hub_node.last_ping:
                    ping_dt = u_hub_node.last_ping
                    if ping_dt.tzinfo is None:
                        ping_dt = ping_dt.replace(tzinfo=timezone.utc)
                    if (now_utc - ping_dt).total_seconds() < 600:
                        is_active = True

            if is_active:
                active_count += 1
            total_volume_sum += vol

            items.append(
                schemas.MiningReferralItem(
                    id=str(u.id),
                    name=user_display_name,
                    created_at=u.created_at.isoformat()
                    if u.created_at
                    else now_utc.isoformat(),
                    trade_volume_usdt=vol,
                    total_mined_depth=mined_depth,
                    referral_bonus_earned=bonus,
                    has_welcome_bonus=has_welcome,
                    status="active" if is_active else "idle",
                    node_uuid=u_hub_node.node_uuid if u_hub_node else None,
                    # Mining rewards flow ONLY through the node-level link.
                    # A user-level invite without this link earns nothing —
                    # surface it so "listed but not counting" is visible.
                    node_linked=bool(
                        u_hub_node
                        and u_hub_node.referrer_node_uuid
                        and u_hub_node.referrer_node_uuid in possible_node_uuids
                    ),
                )
            )

        # Process Referred Nodes (not already processed)
        for r_node in ref_nodes:
            if r_node.node_uuid in seen_ids:
                continue
            seen_ids.add(r_node.node_uuid)

            stmt_vol = select(
                func.sum(models.HubTelemetryReport.trade_volume_usdt)
            ).where(
                models.HubTelemetryReport.node_uuid == r_node.node_uuid,
                # Eligible-only, consistent with the invitee's own volume card.
                models.HubTelemetryReport.is_mining_eligible.is_(True),
            )
            res_vol = await db.execute(stmt_vol)
            vol = float(res_vol.scalar() or 0.0)

            # Per-referral share of the exact total bonus (see above).
            bonus = _row_bonus(r_node.node_uuid)

            is_active = False
            if r_node.last_ping:
                ping_dt = r_node.last_ping
                if ping_dt.tzinfo is None:
                    ping_dt = ping_dt.replace(tzinfo=timezone.utc)
                if (now_utc - ping_dt).total_seconds() < 600:
                    is_active = True

            if is_active:
                active_count += 1

            total_volume_sum += vol

            items.append(
                schemas.MiningReferralItem(
                    id=r_node.node_uuid,
                    name=r_node.name or f"Node-{r_node.node_uuid[:8]}",
                    created_at=r_node.created_at.isoformat()
                    if r_node.created_at
                    else now_utc.isoformat(),
                    trade_volume_usdt=vol,
                    total_mined_depth=r_node.total_mined or 0.0,
                    referral_bonus_earned=bonus,
                    has_welcome_bonus=r_node.has_welcome_bonus,
                    status="active" if is_active else "idle",
                    node_uuid=r_node.node_uuid,
                    node_linked=bool(
                        r_node.referrer_node_uuid
                        and r_node.referrer_node_uuid in possible_node_uuids
                    ),
                )
            )

        return schemas.MiningReferralsResponse(
            total_invited=len(items),
            active_referrals=active_count,
            total_referral_rewards_depth=exact_total_bonus,
            total_referral_volume_usdt=total_volume_sum,
            referrals=items,
        )
    except Exception as e:
        logger.error(f"Error in get_mining_referrals_impl: {e}", exc_info=True)
        return schemas.MiningReferralsResponse(
            total_invited=0,
            active_referrals=0,
            total_referral_rewards_depth=0.0,
            total_referral_volume_usdt=0.0,
            referrals=[],
        )


@router.get("/mining/referrals", response_model=schemas.MiningReferralsResponse)
async def get_mining_referrals(
    authorization: Optional[str] = Header(None),
    x_node_uuid: Optional[str] = Header(None),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    db: AsyncSession = Depends(get_db),
):
    # Resolve the authenticated user (if any) so they can see their own referrals.
    current_user_obj = None
    if authorization and authorization.startswith("Bearer "):
        try:
            from .auth import get_current_user_from_token

            token = authorization.split(" ")[1]
            current_user_obj = await get_current_user_from_token(token, db)
        except Exception as auth_err:
            logger.warning(f"Error extracting user in referrals: {auth_err}")

    # Node-scoped access requires valid node credentials. Without this, anyone
    # could read another node's referral list by spoofing X-Node-UUID. An
    # authenticated user querying their own node gets it via their referral code.
    if x_node_uuid:
        await _verify_node_credentials(db, x_node_uuid, x_node_secret)

    return await get_mining_referrals_impl(
        db=db,
        authorization=authorization,
        x_node_uuid=x_node_uuid,
        current_user_obj=current_user_obj,
    )


async def _verify_node_signature(
    db: AsyncSession,
    x_node_uuid: Optional[str],
    x_node_secret: Optional[str],
    x_node_signature: Optional[str],
    body_bytes: bytes,
    x_timestamp: Optional[str] = None,
) -> models.HubNode:
    if not x_node_uuid or not x_node_secret or not x_node_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing node credentials or signature headers.",
        )

    # Replay protection: when the client provides a request timestamp, reject
    # anything outside a 5-minute window. Absent header -> legacy behaviour
    # (older bots stay compatible; they are identified by the warning log).
    if x_timestamp:
        try:
            ts_ms = int(x_timestamp)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed X-Timestamp header.",
            )
        drift_ms = abs(int(time.time() * 1000) - ts_ms)
        if drift_ms > 300_000:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Stale request timestamp (possible replay).",
            )
    else:
        logger.debug("Telemetry request without X-Timestamp (legacy client).")

    stmt = select(models.HubNode).where(models.HubNode.node_uuid == x_node_uuid)
    res = await db.execute(stmt)
    node = res.scalars().first()

    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not registered."
        )

    if node.is_banned:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Node is banned."
        )

    # Verify secret. The node must have completed registration (secret_hash set).
    # We NEVER auto-assign a secret from the caller: that would let anyone claim a node
    # by simply presenting a fresh secret.
    secret_hash = hashlib.sha256(x_node_secret.encode()).hexdigest()
    if not node.secret_hash or node.secret_hash != secret_hash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid node credentials.",
        )

    # Verify HMAC-SHA256 signature of body_bytes using x_node_secret as key.
    # The raw secret must be provided because the hub only stores its sha256 hash,
    # which cannot be used to compute an HMAC. This is a deliberate trade-off: the
    # secret travels over TLS, but is never persisted server-side.
    expected_sig = hmac.new(
        x_node_secret.encode(), body_bytes, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(x_node_signature, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid signature. Telemetry payload may have been tampered.",
        )

    return node


def _node_owner_keys(node: Optional[models.HubNode]) -> set:
    """
    Returns a set of stable "owner" keys for a node.

    These are used to decide whether telemetry may be attributed to a node:
    a node may only attribute trades to itself or to another node owned by the
    same account (same user referral code, same exchange UID on ANY supported
    exchange, or same bound EVM wallet).
    """
    keys = set()
    if not node:
        return keys
    if node.node_referral_code:
        keys.add(f"ref:{node.node_referral_code}")
    for uid_attr in ("weex_uid", "bitget_uid", "bybit_uid", "okx_uid"):
        uid_val = getattr(node, uid_attr, None)
        if uid_val:
            keys.add(f"uid:{str(uid_val).strip()}")
    if node.wallet_address:
        keys.add(f"wallet:{node.wallet_address.strip().lower()}")
    return keys


async def _verify_attribution(
    db: AsyncSession,
    auth_node: models.HubNode,
    attribution_node_uuid: Optional[str],
) -> str:
    """
    Verifies that a telemetry report may be attributed to the given node.

    A node may attribute telemetry only to:
      * itself, or
      * a node owned by the same account (referral code / exchange UID on any
        supported exchange / EVM wallet).

    Prevents clients from spoofing attribution to arbitrary other nodes.
    """
    if not attribution_node_uuid:
        return auth_node.node_uuid
    if attribution_node_uuid == auth_node.node_uuid:
        return attribution_node_uuid

    target_stmt = select(models.HubNode).where(
        models.HubNode.node_uuid == attribution_node_uuid
    )
    target_res = await db.execute(target_stmt)
    target_node = target_res.scalars().first()
    if target_node is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Attribution node is not registered.",
        )

    auth_keys = _node_owner_keys(auth_node)
    target_keys = _node_owner_keys(target_node)
    if auth_keys and auth_keys.intersection(target_keys):
        return attribution_node_uuid

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Attribution to another user's node is not allowed.",
    )


async def _verify_source_server(
    db: AsyncSession,
    source_node_uuid: Optional[str],
    attribution_node_uuid: Optional[str] = None,
) -> Optional[str]:
    """Only nodes flagged as mining servers may act as a telemetry source.

    Exception: a report sourced from the very node it is attributed to
    (self-source, the common single-node case) needs no server privilege —
    the commission recipient is the node itself, so there is nothing to
    gate. Cross-node sourcing still requires the mining-server flag.
    """
    if not source_node_uuid:
        return None
    if attribution_node_uuid and source_node_uuid == attribution_node_uuid:
        return source_node_uuid
    stmt = select(models.HubNode).where(models.HubNode.node_uuid == source_node_uuid)
    res = await db.execute(stmt)
    node = res.scalars().first()
    if node is None or not node.is_mining_server:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Source server node is not a registered mining server.",
        )
    return source_node_uuid


async def _get_active_mining_config(db: AsyncSession) -> Optional[models.MiningConfig]:
    stmt = select(models.MiningConfig).limit(1)
    res = await db.execute(stmt)
    cfg = res.scalars().first()
    if not cfg:
        # Create default config
        cfg = models.MiningConfig(
            is_mining_enabled=False,
            eligible_exchanges=[
                "weex",
                "weex_futures",
                "weex_spot",
                "okx",
                "okx_futures",
                "okx_spot",
                "bybit",
                "bybit_futures",
                "bybit_spot",
                "bitget",
                "bitget_futures",
                "bitget_spot",
            ],
            daily_emission_base=547945.21,
            halving_interval_days=365,
            min_trade_duration_sec=30,
            min_trade_pnl_abs=0.0,
            referral_mining_boost=0.10,
            rebate_rates={
                "weex_futures": 0.60,
                "weex_spot": 0.45,
                "weex": 0.60,
                "okx_futures": 0.30,
                "okx_spot": 0.30,
                "okx": 0.30,
                "bybit_futures": 0.50,
                "bybit_spot": 0.50,
                "bybit": 0.50,
                "binance_futures": 0.25,
                "bitget_futures": 0.35,
                "bitget_spot": 0.35,
                "bitget": 0.35,
                "hyperliquid_futures": 0.50,
                "hyperliquid_spot": 0.50,
                "hyperliquid": 0.50,
            },
            exchange_multipliers={
                "bitget": 2.0,
                "bitget_futures": 2.0,
                "bitget_spot": 2.0,
                "bybit": 1.0,
                "okx": 1.0,
                "weex": 1.0,
                "hyperliquid": 1.0,
                "hyperliquid_futures": 1.0,
            },
        )
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    return cfg


async def _find_user_id_by_wallet(
    db: AsyncSession, wallet_addr: Optional[str]
) -> Optional[int]:
    """Return the user_id whose AppConfig has this wallet bound as their mining wallet.

    Exchange-agnostic: scans every exchange section (plus top level) via
    shared collectors, so a legacy account is linked no matter which
    exchange section the wallet was bound through.
    """
    from bot_module.node_identity import collect_wallet_addresses

    if not wallet_addr:
        return None
    clean = wallet_addr.strip().lower()
    cfg_res = await db.execute(
        select(models.AppConfig).where(models.AppConfig.exchange_settings.isnot(None))
    )
    for cfg in cfg_res.scalars().all():
        for bound in collect_wallet_addresses(cfg.exchange_settings or {}):
            if bound.lower() == clean:
                return cfg.user_id
    return None


async def _resolve_user_wallet_node(db: AsyncSession, user_id: int) -> Optional[str]:
    """Return the user's wallet-bound mining node UUID if it exists as a HubNode.

    The node identity is read from the user's AppConfig across ALL exchange
    sections (shared collectors) — historically only the weex section was
    consulted, which orphaned bitget/bybit/okx users.
    """
    from bot_module.node_identity import collect_mining_node_uuids

    cfg_res = await db.execute(
        select(models.AppConfig).where(models.AppConfig.user_id == user_id)
    )
    cfg = cfg_res.scalars().first()
    if not cfg or not cfg.exchange_settings:
        return None
    for wallet_uuid in collect_mining_node_uuids(cfg.exchange_settings):
        node_res = await db.execute(
            select(models.HubNode.node_uuid).where(
                models.HubNode.node_uuid == wallet_uuid
            )
        )
        if node_res.scalar():
            return wallet_uuid
    return None


async def _resolve_wallet_node_owner(
    db: AsyncSession, node_id: Optional[str]
) -> Optional[int]:
    """Return the user_id who owns the given wallet mining node.

    Inverse of ``_resolve_user_wallet_node``: scans AppConfig rows whose
    exchange_settings (ANY exchange section, shared collectors) reference
    the node as mining_node_uuid. Historically only the weex section was
    scanned, which orphaned bitget/bybit/okx users.
    """
    from bot_module.node_identity import collect_mining_node_uuids

    if not node_id:
        return None
    cfg_res = await db.execute(
        select(models.AppConfig).where(models.AppConfig.exchange_settings.isnot(None))
    )
    for cfg in cfg_res.scalars().all():
        if node_id in collect_mining_node_uuids(cfg.exchange_settings or {}):
            return cfg.user_id
    return None


async def _resolve_user_node(db: AsyncSession, user_id: int) -> Optional[str]:
    """Resolve a user's mining node UUID (wallet node first, then referral-code link)."""
    wallet_uuid = await _resolve_user_wallet_node(db, user_id)
    if wallet_uuid:
        return wallet_uuid

    user_res = await db.execute(select(models.User).where(models.User.id == user_id))
    user = user_res.scalars().first()
    if user and user.referral_code:
        hn_res = await db.execute(
            select(models.HubNode.node_uuid)
            .where(models.HubNode.node_referral_code == user.referral_code)
            .limit(1)
        )
        real_uuid = hn_res.scalar()
        if real_uuid:
            return real_uuid

    return None


async def _resolve_mining_referrer(
    db: AsyncSession, node_id: Optional[str]
) -> Optional[str]:
    """
    Resolve the referrer node_uuid for a mining node, mirroring the daily epoch
    processor (tasks.py) so the live estimate credits the exact same nodes.

    Priority: the node's explicit referrer link, then the owner user's own
    referral relationship resolved to the referrer's mining node.

    Parity rules with tasks._resolve_referrer: self-references and banned
    referrer nodes yield None so the live estimate never exceeds the payout.
    """
    if not node_id:
        return None

    async def _valid_ref(candidate_uuid: Optional[str]) -> Optional[str]:
        if not candidate_uuid or candidate_uuid == node_id:
            return None
        b_res = await db.execute(
            select(models.HubNode.is_banned).where(
                models.HubNode.node_uuid == candidate_uuid
            )
        )
        if b_res.scalar():
            return None
        return candidate_uuid

    n_res = await db.execute(
        select(models.HubNode.referrer_node_uuid).where(
            models.HubNode.node_uuid == node_id
        )
    )
    ref_uuid = n_res.scalar()
    if ref_uuid:
        return await _valid_ref(ref_uuid)

    owner_user_id = await _resolve_wallet_node_owner(db, node_id)
    if not owner_user_id:
        code_res = await db.execute(
            select(models.HubNode.node_referral_code).where(
                models.HubNode.node_uuid == node_id
            )
        )
        code = code_res.scalar()
        if code:
            u_res = await db.execute(
                select(models.User).where(models.User.referral_code == code)
            )
            u = u_res.scalars().first()
            if u:
                owner_user_id = u.id

    if not owner_user_id:
        return None

    owner_res = await db.execute(
        select(models.User).where(models.User.id == owner_user_id)
    )
    owner = owner_res.scalars().first()
    if not owner or not owner.referred_by_user_id:
        return None

    return await _valid_ref(await _resolve_user_node(db, owner.referred_by_user_id))


async def _load_mining_share_config(
    db: AsyncSession,
):
    """
    Return (default_user_share, server_shares) mirroring tasks.py: the default
    share comes from NodeMiningConfig (safe fallback 75%), plus per-server
    shares registered via HubServerConfig.
    """
    node_cfg_res = await db.execute(
        select(models.NodeMiningConfig).where(models.NodeMiningConfig.id == 1)
    )
    node_config_obj = node_cfg_res.scalar_one_or_none()
    if node_config_obj and node_config_obj.user_reward_share_percent > 0.0:
        share_pct = node_config_obj.user_reward_share_percent / 100.0
    else:
        share_pct = 0.75

    server_cfg_stmt = select(models.HubServerConfig)
    server_cfg_res = await db.execute(server_cfg_stmt)
    server_shares = {}
    for s_cfg in server_cfg_res.scalars().all():
        if s_cfg.user_reward_share_percent and s_cfg.user_reward_share_percent > 0.0:
            server_shares[s_cfg.node_uuid] = s_cfg.user_reward_share_percent / 100.0
    return share_pct, server_shares


async def _resolve_operator_root_id(db: AsyncSession) -> Optional[str]:
    """
    Resolve the hub operator root node (fee recipient for reports without a
    source server), mirroring tasks.py.

    Priority:
      1. A node explicitly flagged is_operator (manual override).
      2. The first admin (by registration) who bound a wallet mining node.
    """
    op_stmt = select(models.HubNode).where(models.HubNode.is_operator.is_(True))
    op_res = await db.execute(op_stmt)
    op_node = op_res.scalars().first()
    if op_node:
        return op_node.node_uuid

    admin_stmt = (
        select(models.User)
        .where(models.User.role == "admin")
        .order_by(models.User.id.asc())
    )
    admin_res = await db.execute(admin_stmt)
    for admin_user in admin_res.scalars().all():
        wallet_uuid = await _resolve_user_wallet_node(db, admin_user.id)
        if wallet_uuid:
            return wallet_uuid
    return None


def _resolve_report_multiplier(cfg, report) -> float:
    """
    Resolve the effective mining multiplier for a stored telemetry report.

    Priority:
      1. The LIVE MiningConfig entry for the report's exchange (exact or base
         name). This makes newly enabled/changed multipliers apply immediately
         to the Today's Est. Reward card and to any epoch that is not settled
         yet, regardless of what was stamped on the report at submission time
         (or left at the default 1.0 by paths that never stamp it, e.g.
         crud.save_hub_telemetry_report).
      2. The value stamped on the report at submission time (mining_multiplier),
         used as a historical fallback when the current config has no entry for
         this exchange.
      3. 1.0.
    """
    nft_bonus = 0.0
    if isinstance(getattr(report, "market_context", None), dict):
        try:
            nft_bonus = float(report.market_context.get("nft_multiplier_bonus") or 0.0)
        except (ValueError, TypeError):
            pass

    ex = str(getattr(report, "exchange_id", None) or "").lower().strip()
    if ex and cfg:
        live_mult = _get_exchange_multiplier(cfg, ex)
        if live_mult != 1.0:
            return round(live_mult + nft_bonus, 2)

    stamped = getattr(report, "mining_multiplier", None)
    try:
        stamped_val = float(stamped) if stamped is not None else 1.0
    except (TypeError, ValueError):
        stamped_val = 1.0
    return stamped_val


async def estimate_live_epoch_reward(
    db: AsyncSession,
    cfg,
    daily_emission: float,
    target_node_uuid: Optional[str],
    reports,
) -> float:
    """
    Live estimate of today's mining reward for a node, matching the daily
    MiningLedger calculation: (gross base reward - node commission) + referral
    bonus. Welcome bonus is a one-time milestone grant and is excluded.

    Commission mirrors tasks.py: per report, the node keeps server_share of the
    gross base reward (default share from NodeMiningConfig / per-server from
    HubServerConfig); the rest is the operator/server commission. Referral
    bonuses are emission-pool bonuses and are NOT subject to commission.
    """
    if not reports or not target_node_uuid:
        return 0.0

    node_rebates = {}
    node_weighted_points = {}
    node_unboosted_points = {}
    for rep in reports:
        nid = rep.node_uuid
        if not nid:
            continue
        reb = rep.estimated_rebate_usdt or 0.0
        mult = _resolve_report_multiplier(cfg, rep)
        safe_mult = max(0.0, mult)
        nft_bonus = (
            float((rep.market_context or {}).get("nft_multiplier_bonus", 0.0))
            if isinstance(rep.market_context, dict)
            else 0.0
        )
        effective_mult = safe_mult + nft_bonus

        node_rebates[nid] = node_rebates.get(nid, 0.0) + reb
        node_weighted_points[nid] = node_weighted_points.get(nid, 0.0) + (
            reb * effective_mult
        )
        node_unboosted_points[nid] = node_unboosted_points.get(nid, 0.0) + (
            reb * safe_mult
        )
    if not node_weighted_points:
        return 0.0

    base_pts = {}
    ref_pts = {}
    total_pts = 0.0
    for nid, w_pts in node_weighted_points.items():
        base_pts[nid] = base_pts.get(nid, 0.0) + w_pts
        total_pts += w_pts
        ref_uuid = await _resolve_mining_referrer(db, nid)
        if ref_uuid:
            unboosted_w = node_unboosted_points.get(nid, w_pts)
            rp = unboosted_w * cfg.referral_mining_boost
            ref_pts[ref_uuid] = ref_pts.get(ref_uuid, 0.0) + rp
            total_pts += rp

    if total_pts <= 0:
        return 0.0

    token_per_pt = daily_emission / total_pts
    gross_base = base_pts.get(target_node_uuid, 0.0) * token_per_pt
    referral_bonus = ref_pts.get(target_node_uuid, 0.0) * token_per_pt
    if gross_base <= 0 and referral_bonus <= 0:
        return 0.0

    share_pct, server_shares = await _load_mining_share_config(db)

    target_total_weighted = node_weighted_points.get(target_node_uuid, 0.0)
    net_base = 0.0
    for rep in reports:
        if rep.node_uuid != target_node_uuid:
            continue
        rb = rep.estimated_rebate_usdt or 0.0
        mult = _resolve_report_multiplier(cfg, rep)
        w_rb = rb * mult
        if target_total_weighted <= 0 or w_rb <= 0:
            continue
        report_ratio = w_rb / target_total_weighted
        gross = gross_base * report_ratio
        server_share = server_shares.get(rep.source_node_uuid, share_pct)
        net_base += gross * server_share

    return net_base + referral_bonus


def _live_trade_mode_filter():
    """SQLAlchemy filter matching LIVE trades (case-insensitive).

    Paper (sandbox) trades must never feed promo quests, mining volumes or
    activity: they are practice fills, not broker volume. Legacy rows
    without a recorded mode predate paper trading and count as live.
    """
    return or_(
        models.HubTelemetryReport.trade_mode.is_(None),
        func.lower(models.HubTelemetryReport.trade_mode) == "live",
    )


def score_trade_with_reason(
    report: schemas.TelemetryReportCreate, config: models.MiningConfig
) -> tuple[float, Optional[str]]:
    """
    Quality gate + weight. Returns (score, reject_reason).

    score == 0 means the trade is not mining-eligible and reject_reason holds
    a human-readable cause suitable for UI display (stored on the report as
    verification_error until/unless the broker verifier overrides it).
    """
    # 1. Must be a LIVE trade (not testnet, demo, or paper)
    trade_mode_str = str(getattr(report, "trade_mode", "") or "LIVE").upper()
    if trade_mode_str != "LIVE":
        return 0.0, "trade is not LIVE"

    raw_exchange = getattr(report, "exchange_id", None)
    from bot_module.exchanges.native.mining_scope import (
        is_native_mining_exchange,
        native_mainnet_mining_venue,
    )

    native_report = is_native_mining_exchange(raw_exchange)
    if native_report and not native_mainnet_mining_venue(
        raw_exchange,
        getattr(report, "market_type", None),
        getattr(report, "trade_mode", None),
        getattr(config, "eligible_exchanges", None),
    ):
        return 0.0, "Native mining requires an explicitly enabled, live Mainnet perp"
    if raw_exchange and not native_report:
        exch_str = str(raw_exchange).lower().strip()
        if "testnet" in exch_str or "demo" in exch_str:
            return 0.0, "trade is on testnet / demo"

        # 2. Exchange must be eligible for mining
        eligible = [
            str(e).lower().replace("_testnet", "")
            for e in (getattr(config, "eligible_exchanges", []) or [])
        ]
        if eligible:
            clean_exch = exch_str.replace("_testnet", "")
            mtype = str(getattr(report, "market_type", "") or "futures").lower()
            lookup = f"{clean_exch}_{mtype}"
            if clean_exch not in eligible and lookup not in eligible:
                return (
                    0.0,
                    f"exchange '{raw_exchange}' is not eligible for trade mining",
                )

    # 3. Must have valid entry/exit prices
    if (
        not report.entry_price
        or not report.exit_price
        or report.entry_price <= 0
        or report.exit_price <= 0
    ):
        return 0.0, "invalid entry/exit prices"

    # 4. Quality gate evaluation (hold time & price movement)
    operator = (getattr(config, "quality_gate_operator", "AND") or "AND").upper()

    # Duration check (anti-wash trading)
    min_dur = getattr(config, "min_trade_duration_sec", 0) or 0
    if min_dur > 0:
        if not report.trade_duration_sec:
            dur_ok = False
            dur_reason = f"missing trade duration (min {min_dur}s)"
        elif report.trade_duration_sec < min_dur:
            dur_ok = False
            dur_reason = f"hold time {report.trade_duration_sec}s < min {min_dur}s"
        else:
            dur_ok = True
            dur_reason = None
    else:
        dur_ok = True
        dur_reason = None

    # Price movement check (anti-instant-exit)
    min_move = getattr(config, "min_price_movement_percent", 0.0) or 0.0
    movement_percent = (
        abs(report.exit_price - report.entry_price) / report.entry_price * 100
    )
    if min_move > 0:
        if movement_percent < min_move:
            move_ok = False
            move_reason = f"price movement {movement_percent:.3f}% < min {min_move}%"
        else:
            move_ok = True
            move_reason = None
    else:
        move_ok = True
        move_reason = None

    if operator == "OR":
        # At least one condition must be satisfied.
        # Fails only if both active conditions fail.
        if not dur_ok and not move_ok:
            return 0.0, f"{dur_reason} and {move_reason}"
        if not dur_ok and min_move <= 0:
            return 0.0, dur_reason
        if not move_ok and min_dur <= 0:
            return 0.0, move_reason
    else:
        # Default "AND": both conditions must be satisfied.
        if not dur_ok:
            return 0.0, dur_reason
        if not move_ok:
            return 0.0, move_reason

    # Weight: longer duration gets a higher score up to 1.0 (cap at 1h)
    score = 1.0
    if report.trade_duration_sec:
        duration_factor = min(report.trade_duration_sec / 3600, 1.0)
        score *= 0.5 + 0.5 * duration_factor

    return round(score, 4), None


def _score_trade(
    report: schemas.TelemetryReportCreate, config: models.MiningConfig
) -> float:
    """
    Quality gate + weight for mining-eligible trades. Returns 0.0-1.0.

    A score of 0 makes the trade non-eligible (hard gate). The gates are:
    LIVE trade, minimum hold time (missing duration fails too), valid prices
    and minimum absolute price movement. The remaining 0.5-1.0 value weights
    longer-held trades; it is stored on the report but does NOT change payout
    size — rewards are proportional to verified rebate within the node.
    """
    score, _ = score_trade_with_reason(report, config)
    return score


def _estimate_rebate(
    report: schemas.TelemetryReportCreate, config: models.MiningConfig
) -> float:
    """
    Calculates estimated rebate in USDT based on volume and exchange rates.
    """
    from bot_module.exchanges.native.mining_scope import is_native_mining_exchange

    if is_native_mining_exchange(report.exchange_id):
        return 0.0
    if not report.trade_volume_usdt or report.trade_volume_usdt <= 0:
        return 0.0

    # Assume 0.05% average trading fee rate
    fee_rate = 0.0005

    exchange_key = report.exchange_id or "weex"
    market_key = report.market_type or "futures"

    lookup_key = f"{exchange_key}_{market_key}"
    rebate_rate = config.rebate_rates.get(lookup_key)
    if rebate_rate is None:
        rebate_rate = config.rebate_rates.get(exchange_key, 0.60)

    estimated_rebate = report.trade_volume_usdt * fee_rate * rebate_rate
    return round(estimated_rebate, 6)


def _get_exchange_multiplier(
    config: Optional[models.MiningConfig], exchange_id: Optional[str]
) -> float:
    """
    Returns the mining reward point multiplier for a given exchange.
    Checks exact match first (e.g. 'bitget_futures'), then base name ('bitget').
    Case-insensitive on both exchange_id and configuration keys.
    Defaults to 1.0. Supports negative values for partner penalty/burn mode.
    """
    if not config or not exchange_id:
        return 1.0
    raw_multipliers = getattr(config, "exchange_multipliers", None) or {}
    multipliers = {str(k).lower().strip(): v for k, v in raw_multipliers.items()}
    ex = str(exchange_id).lower().strip()
    if ex in multipliers:
        try:
            return float(multipliers[ex])
        except (ValueError, TypeError):
            return 1.0
    base = ex.split("_")[0]
    if base in multipliers:
        try:
            return float(multipliers[base])
        except (ValueError, TypeError):
            return 1.0
    # Also check if any configured key shares the base exchange name (e.g. "bitget_futures" when exchange is "bitget")
    for k, v in multipliers.items():
        if k.split("_")[0] == base:
            try:
                return float(v)
            except (ValueError, TypeError):
                return 1.0
    return 1.0


@router.get("/mining/node-trades")
async def get_node_trades(
    page: int = 1,
    limit: int = 20,
    status_filter: Optional[str] = None,
    exchange: Optional[str] = None,
    search: Optional[str] = None,
    scope: Optional[str] = "all",
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    db: AsyncSession = Depends(get_db),
):
    """Returns paginated telemetry trade reports for the authenticated node."""
    from sqlalchemy import func, or_
    import math

    node = await _verify_node_credentials(db, x_node_uuid, x_node_secret)

    # The node sees its own telemetry plus that of directly referred nodes
    # (referrer_node_uuid points back at this node), matching what the hub's
    # user-facing trades view shows.
    my_node_uuids = [node.node_uuid]
    ref_node_uuids = []
    ref_nodes_stmt = select(models.HubNode.node_uuid).where(
        models.HubNode.referrer_node_uuid == node.node_uuid
    )
    ref_nodes_res = await db.execute(ref_nodes_stmt)
    for nuuid in ref_nodes_res.scalars().all():
        if nuuid not in ref_node_uuids and nuuid not in my_node_uuids:
            ref_node_uuids.append(nuuid)

    stmt = select(models.HubTelemetryReport)
    if scope and scope.lower() == "my":
        filters = [models.HubTelemetryReport.node_uuid.in_(my_node_uuids)]
    elif scope and scope.lower() == "referrals":
        filters = [models.HubTelemetryReport.node_uuid.in_(ref_node_uuids or ["none"])]
    else:
        all_uuids = list(set(my_node_uuids + ref_node_uuids))
        filters = [models.HubTelemetryReport.node_uuid.in_(all_uuids)]

    # Mining views show live broker volume only: paper (sandbox) fills are
    # practice, not mining. They stay visible in raw telemetry/analytics.
    filters.append(_live_trade_mode_filter())

    if status_filter and status_filter.upper() != "ALL":
        filters.append(
            models.HubTelemetryReport.verification_status == status_filter.upper()
        )

    if exchange and exchange.lower() != "all":
        filters.append(
            func.lower(models.HubTelemetryReport.exchange_id) == exchange.lower()
        )

    if search:
        search_pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                models.HubTelemetryReport.symbol.ilike(search_pattern),
                models.HubTelemetryReport.broker_trade_id.ilike(search_pattern),
            )
        )

    if filters:
        stmt = stmt.where(*filters)

    count_stmt = select(func.count()).select_from(stmt.subquery())
    count_res = await db.execute(count_stmt)
    total_count = count_res.scalar() or 0

    offset = (page - 1) * limit
    stmt = (
        stmt.order_by(models.HubTelemetryReport.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    res = await db.execute(stmt)
    reports = res.scalars().all()

    # Resolve a friendly display name for each telemetry's actual node, mirroring
    # the hub's user-facing trades view: the account that owns the referral code,
    # else the node name.
    report_node_uuids = {r.node_uuid for r in reports if r.node_uuid}
    name_map = {}
    if report_node_uuids:
        owner_stmt = (
            select(models.HubNode.node_uuid, models.User.username, models.User.email)
            .join(
                models.User,
                models.User.referral_code == models.HubNode.node_referral_code,
            )
            .where(models.HubNode.node_uuid.in_(report_node_uuids))
        )
        owner_res = await db.execute(owner_stmt)
        for nuuid, uname, uemail in owner_res.all():
            name_map[nuuid] = uname or (uemail.split("@")[0] if uemail else nuuid)

        for nuuid in report_node_uuids:
            if nuuid in name_map:
                continue
            hn_res = await db.execute(
                select(models.HubNode).where(models.HubNode.node_uuid == nuuid)
            )
            hn = hn_res.scalars().first()
            if hn and hn.name:
                name_map[nuuid] = hn.name
            else:
                name_map[nuuid] = nuuid

    items = []
    for r in reports:
        is_own = bool(r.node_uuid == node.node_uuid)
        items.append(
            {
                "id": str(r.id),
                "userId": None,
                "username": name_map.get(r.node_uuid, r.node_uuid or ""),
                "nodeUuid": r.node_uuid or "",
                "isOwnTrade": is_own,
                "symbol": r.symbol,
                "direction": r.direction,
                "exchangeId": r.exchange_id,
                "marketType": r.market_type,
                "tradeVolumeUsdt": r.trade_volume_usdt or 0.0,
                "brokerTradeId": r.broker_trade_id or "",
                "entryBrokerTradeIds": r.entry_broker_trade_ids or [],
                "closeBrokerTradeIds": r.close_broker_trade_ids or [],
                "verificationStatus": r.verification_status or "PENDING",
                "verificationError": r.verification_error,
                "verifiedVolumeUsdt": r.verified_volume_usdt,
                "isMiningEligible": bool(r.is_mining_eligible),
                "score": r.score,
                "rewardTokens": r.reward_tokens or 0.0,
                "miningMultiplier": r.mining_multiplier,
                "nftPassType": (r.market_context or {}).get("nft_pass_type")
                if isinstance(r.market_context, dict)
                else None,
                "nftMultiplierBonus": float(
                    (r.market_context or {}).get("nft_multiplier_bonus", 0.0)
                )
                if isinstance(r.market_context, dict)
                else 0.0,
                "createdAt": r.created_at.isoformat() if r.created_at else "",
            }
        )

    total_pages = math.ceil(total_count / limit) if limit > 0 else 1

    return {
        "total": total_count,
        "page": page,
        "limit": limit,
        "totalPages": total_pages,
        "items": items,
    }


@router.post("/mining/nft/refresh")
async def refresh_node_nft_status(
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    db: AsyncSession = Depends(get_db),
):
    """
    On-demand force refresh of the node's Arbitrum One ERC-1155 NFT Pass status.
    """
    node = await _verify_node_credentials(db, x_node_uuid, x_node_secret)
    wallet = node.wallet_address
    if not wallet and node.node_referral_code:
        user_res = await db.execute(
            select(models.User.id).where(
                models.User.referral_code == node.node_referral_code
            )
        )
        uid = user_res.scalar()
        if uid:
            u_cfg = await crud.get_config_model(db, uid)
            if u_cfg and u_cfg.exchange_settings:
                from bot_module.node_identity import primary_wallet_address

                u_wallet = primary_wallet_address(u_cfg.exchange_settings)
                if u_wallet:
                    wallet = u_wallet
                    node.wallet_address = u_wallet
                    try:
                        await db.commit()
                    except Exception:
                        pass

    if not wallet:
        return {
            "success": False,
            "has_nft": False,
            "hasNft": False,
            "message": "No wallet address bound to this node. Please bind your EVM wallet first.",
            "token_id": None,
            "tokenId": None,
            "bonus_multiplier": 0.0,
            "bonusMultiplier": 0.0,
        }

    from api.nft_verifier import verify_wallet_nft

    nft_info = await verify_wallet_nft(wallet, force_refresh=True)
    return {
        "success": True,
        "wallet": wallet,
        "tier": nft_info.get("pass_type"),
        "hasNft": nft_info.get("has_nft", False),
        "tokenId": nft_info.get("token_id"),
        "bonusMultiplier": float(nft_info.get("bonus_multiplier", 0.0)),
        **nft_info,
    }


@router.post("/telemetry/report", status_code=status.HTTP_201_CREATED)
async def post_telemetry_report(
    request: Request,
    report: schemas.TelemetryReportCreate,
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    x_node_signature: Optional[str] = Header(None, alias="X-Node-Signature"),
    x_timestamp: Optional[str] = Header(None, alias="X-Timestamp"),
    db: AsyncSession = Depends(get_db),
):
    """
    Submits authenticated anonymous trade telemetry data from a node.
    """
    body_bytes = await request.body()
    auth_node = await _verify_node_signature(
        db,
        x_node_uuid,
        x_node_secret,
        x_node_signature,
        body_bytes,
        x_timestamp=x_timestamp,
    )

    # Attribution is client-controlled; verify it resolves to the authenticated
    # node itself or to a node owned by the same account.
    resolved_attribution = await _verify_attribution(
        db, auth_node, report.attribution_node_uuid
    )

    # The source server is client-controlled too; only nodes flagged as mining
    # servers may be used (commission for this trade routes to that server).
    # Self-sourced reports (source == attribution) are exempt: the recipient
    # is the node itself.
    resolved_source = await _verify_source_server(
        db, report.source_node_uuid, resolved_attribution
    )

    trade_mode_str = str(getattr(report, "trade_mode", "") or "LIVE").upper()
    exch_str = str(getattr(report, "exchange_id", "") or "").lower()
    if trade_mode_str != "LIVE" or "testnet" in exch_str or "demo" in exch_str:
        logger.info(
            f"[hub] Ignoring non-live / testnet telemetry report: exchange={report.exchange_id}, mode={trade_mode_str}"
        )
        return {
            "status": "skipped",
            "message": "Testnet / non-live trades are not accepted for trade mining telemetry.",
        }

    from bot_module.exchanges.native.mining_scope import (
        NATIVE_REPORT_PREFIX,
        is_native_mining_exchange,
    )

    # Native Mainnet execution is currently managed on this Hub. External
    # node credentials are not proof of control of a native trading account,
    # and must never claim or overwrite an internal report's scoped ID.
    if is_native_mining_exchange(exch_str) or str(
        report.broker_trade_id or ""
    ).startswith(NATIVE_REPORT_PREFIX):
        return {
            "status": "skipped",
            "message": "Native mining reports require a wallet bound to the managed Hub worker.",
        }

    mining_cfg = await _get_active_mining_config(db)
    is_mining_eligible = False
    score = 0.0
    estimated_rebate = 0.0
    gate_reason = None

    if mining_cfg:
        eligible = [
            str(e).lower().replace("_testnet", "")
            for e in (getattr(mining_cfg, "eligible_exchanges", []) or [])
        ]
        clean_exch = exch_str.replace("_testnet", "")
        mtype = str(getattr(report, "market_type", "") or "futures").lower()
        lookup = f"{clean_exch}_{mtype}"
        if clean_exch not in eligible and lookup not in eligible:
            logger.info(
                f"[hub] Ignoring telemetry report from ineligible exchange: {report.exchange_id}"
            )
            return {
                "status": "skipped",
                "message": f"Exchange '{report.exchange_id}' is not an active mining partner.",
            }

    if mining_cfg and mining_cfg.is_mining_enabled:
        score, gate_reason = score_trade_with_reason(report, mining_cfg)
        if score > 0.0:
            is_mining_eligible = True
            estimated_rebate = _estimate_rebate(report, mining_cfg)

    try:
        blocks_data = [
            {"type": b.type, "params": b.params} for b in report.strategy_blocks
        ]

        exch_lower = (report.exchange_id or "").lower()
        is_verifiable = any(
            ex in exch_lower for ex in ("weex", "bybit", "okx", "bitget", "hyperliquid")
        )
        initial_v_status = "PENDING" if is_verifiable else "SKIPPED"
        mining_mult = _get_exchange_multiplier(mining_cfg, report.exchange_id)

        # Check NFT Pass boost for the reporting node's wallet (cached)
        nft_bonus = 0.0
        nft_type = None
        if auth_node and getattr(auth_node, "wallet_address", None):
            try:
                from api.nft_verifier import verify_wallet_nft

                nft_res = await verify_wallet_nft(auth_node.wallet_address)
                if nft_res.get("has_nft"):
                    nft_bonus = float(nft_res.get("bonus_multiplier", 0.0))
                    nft_type = nft_res.get("tier")
            except Exception as e:
                logger.debug(
                    f"[hub] Could not resolve NFT pass for {auth_node.wallet_address}: {e}"
                )

        effective_mult = round(float(mining_mult + nft_bonus), 2)
        market_ctx_dict = (
            report.market_context.model_dump()
            if hasattr(report.market_context, "model_dump")
            else (report.market_context or {})
        )
        if nft_type:
            market_ctx_dict["nft_pass_type"] = nft_type
            market_ctx_dict["nft_multiplier_bonus"] = nft_bonus

        db_report = None
        if report.broker_trade_id:
            existing_stmt = select(models.HubTelemetryReport).where(
                models.HubTelemetryReport.broker_trade_id == report.broker_trade_id
            )
            existing_res = await db.execute(existing_stmt)
            db_report = existing_res.scalar_one_or_none()

        if db_report:
            if db_report.node_uuid and db_report.node_uuid != resolved_attribution:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Trade with this broker_trade_id already exists for another node.",
                )
            # Once a report has been broker-verified and/or attributed to an epoch
            # (and paid from it), its data is frozen: a resubmission must never be
            # able to overwrite verified volume/rebate with unverified client-side
            # values (verification would NOT re-run on the new numbers).
            if (
                db_report.verification_status not in ("LOCAL_ONLY", "PENDING")
                or db_report.epoch_date is not None
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Trade already verified/attribution; resubmission rejected.",
                )
            # Update existing LOCAL_ONLY/PENDING report
            db_report.symbol = report.symbol
            db_report.direction = report.direction
            db_report.entry_price = report.entry_price
            db_report.exit_price = report.exit_price
            db_report.pnl_percent = report.pnl_percent
            db_report.trade_duration_sec = report.trade_duration_sec
            db_report.exit_reason = report.exit_reason
            db_report.trade_mode = report.trade_mode
            db_report.timeframe = report.timeframe
            db_report.max_floating_profit = report.max_floating_profit
            db_report.max_floating_loss = report.max_floating_loss
            db_report.strategy_blocks = blocks_data
            db_report.market_context = market_ctx_dict
            db_report.node_uuid = resolved_attribution
            db_report.source_node_uuid = resolved_source
            db_report.exchange_id = report.exchange_id
            db_report.market_type = report.market_type
            db_report.entry_broker_trade_ids = report.entry_broker_trade_ids
            db_report.close_broker_trade_ids = report.close_broker_trade_ids
            db_report.trade_volume_usdt = report.trade_volume_usdt
            db_report.score = score
            db_report.is_verified = initial_v_status == "SKIPPED"
            db_report.mining_multiplier = effective_mult

            # Only upgrade status from LOCAL_ONLY to PENDING/SKIPPED
            if db_report.verification_status == "LOCAL_ONLY":
                db_report.verification_status = initial_v_status

            db_report.is_mining_eligible = is_mining_eligible
            db_report.estimated_rebate_usdt = estimated_rebate
            db_report.verification_error = gate_reason
        else:
            # Create new report
            db_report = models.HubTelemetryReport(
                symbol=report.symbol,
                direction=report.direction,
                entry_price=report.entry_price,
                exit_price=report.exit_price,
                pnl_percent=report.pnl_percent,
                trade_duration_sec=report.trade_duration_sec,
                exit_reason=report.exit_reason,
                trade_mode=report.trade_mode,
                timeframe=report.timeframe,
                max_floating_profit=report.max_floating_profit,
                max_floating_loss=report.max_floating_loss,
                strategy_blocks=blocks_data,
                market_context=market_ctx_dict,
                node_uuid=resolved_attribution,
                source_node_uuid=resolved_source,
                exchange_id=report.exchange_id,
                market_type=report.market_type,
                broker_trade_id=report.broker_trade_id,
                entry_broker_trade_ids=report.entry_broker_trade_ids,
                close_broker_trade_ids=report.close_broker_trade_ids,
                trade_volume_usdt=report.trade_volume_usdt,
                score=score,
                is_verified=(initial_v_status == "SKIPPED"),
                verification_status=initial_v_status,
                is_mining_eligible=is_mining_eligible,
                estimated_rebate_usdt=estimated_rebate,
                mining_multiplier=effective_mult,
                verification_error=gate_reason,
            )
            db.add(db_report)

        await db.commit()
        return {
            "status": "success",
            "message": "Telemetry report submitted successfully.",
        }
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        logger.error(f"Error submitting telemetry report: {e}", exc_info=True)
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to submit telemetry report.",
        )


@router.get("/telemetry/insights", response_model=List[schemas.TelemetryInsightItem])
async def get_telemetry_insights(
    symbol: Optional[str] = None,
    days: int = 30,
    db: AsyncSession = Depends(get_db),
):
    """
    Aggregates trade telemetry data to return Swarm Intelligence insights.
    """
    try:
        # B11 guardrails: the old code loaded EVERY report of the window into
        # Python (100k+ rows with 200 nodes). Bound the input to the most recent
        # slice - insights over recent data, not an OOM over history.
        days = max(1, min(int(days or 30), 90))
        max_rows = 20000
        time_limit = datetime.now(timezone.utc) - timedelta(days=days)
        query = (
            select(models.HubTelemetryReport)
            .where(models.HubTelemetryReport.created_at >= time_limit)
            .order_by(models.HubTelemetryReport.created_at.desc())
            .limit(max_rows)
        )
        if symbol:
            query = query.where(models.HubTelemetryReport.symbol == symbol)

        result = await db.execute(query)
        reports = result.scalars().all()

        from collections import defaultdict

        combos = defaultdict(list)
        for r in reports:
            block_types = sorted(
                [b.get("type") for b in r.strategy_blocks if b.get("type")]
            )
            if not block_types:
                continue
            combo_key = " + ".join(block_types)
            combos[combo_key].append(r)

        insights = []
        for combo_key, r_list in combos.items():
            total_trades = len(r_list)
            if total_trades < 5:  # Require at least 5 trades to show insights
                continue

            winning_trades = sum(1 for r in r_list if (r.pnl_percent or 0) > 0)
            win_rate = (winning_trades / total_trades) * 100
            avg_pnl = sum(r.pnl_percent or 0.0 for r in r_list) / total_trades

            exit_reasons = defaultdict(int)
            for r in r_list:
                if r.exit_reason:
                    exit_reasons[r.exit_reason] += 1
            best_exits = sorted(
                exit_reasons.keys(), key=lambda k: exit_reasons[k], reverse=True
            )[:3]

            insights.append(
                schemas.TelemetryInsightItem(
                    combo_key=combo_key,
                    win_rate=round(win_rate, 2),
                    total_trades=total_trades,
                    avg_pnl_percent=round(avg_pnl, 4),
                    best_exit_reasons=best_exits,
                )
            )

        insights.sort(key=lambda x: x.win_rate, reverse=True)
        return insights
    except Exception as e:
        logger.error(f"Error calculating telemetry insights: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve swarm intelligence insights.",
        )


@router.post("/mining/process-epoch", status_code=status.HTTP_200_OK)
async def trigger_mining_epoch(
    authorization: Optional[str] = Header(None),
    epoch_date: Optional[str] = Body(default=None, embed=True),
    db: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint to manually trigger mining epoch processing.
    Verifies PENDING trades and distributes token rewards.

    `epoch_date` is an optional ISO date (YYYY-MM-DD) to process instead of
    yesterday (UTC). Only completed past days are accepted — today and the
    future are rejected to avoid finalizing a day that is not fully over.
    """
    admin_key = None
    is_authorized = False

    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            is_authorized = True
        else:
            try:
                from .auth import get_current_user_from_token

                user = await get_current_user_from_token(admin_key, db)
                if user and user.role == "admin":
                    is_authorized = True
            except Exception:
                pass

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to trigger mining epoch.",
        )

    force_date = None
    if epoch_date:
        try:
            force_date = date.fromisoformat(epoch_date)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid epoch_date format. Expected YYYY-MM-DD.",
            )
        if force_date >= datetime.now(timezone.utc).date():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="epoch_date must be a completed past day (before today UTC).",
            )
    else:
        lag_days = int(os.getenv("MINING_EPOCH_LAG_DAYS", "1"))
        force_date = datetime.now(timezone.utc).date() - timedelta(days=lag_days)

    try:
        from tasks import _async_process_mining_epoch

        result = await _async_process_mining_epoch(force_yesterday_date=force_date)
    except Exception as e:
        logger.error(f"Error processing mining epoch: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process mining epoch.",
        )
    if result is False:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mining settlement is unavailable or already running.",
        )
    return {"status": "success", "message": "Mining epoch processed successfully."}


async def _verify_hub_admin_access(
    authorization: Optional[str], db: AsyncSession
) -> None:
    is_authorized = False
    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            is_authorized = True
        else:
            try:
                from .auth import get_current_user_from_token

                user = await get_current_user_from_token(admin_key, db)
                if user and user.role == "admin":
                    is_authorized = True
            except Exception:
                pass

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin authorization required for mining analytics.",
        )


@router.get("/mining/analytics", response_model=schemas.MiningAnalyticsSummaryResponse)
async def get_mining_analytics(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint. Returns comprehensive aggregation across the Central Hub:
    Network scale, trade verification funnel, exchange breakdown (with auto-discovery of new exchanges),
    rebate reconciliation, node metrics, and daily/epoch trends for charting.
    """
    await _verify_hub_admin_access(authorization, db)

    today = datetime.now(timezone.utc).date()
    effective_to = date_to or today
    effective_from = date_from or (today - timedelta(days=30))

    dt_from = datetime.combine(effective_from, dt_time.min, tzinfo=timezone.utc)
    dt_to = datetime.combine(effective_to, dt_time.max, tzinfo=timezone.utc)

    # 1. Network KPIs
    total_users_stmt = select(func.count(models.User.id)).where(
        models.User.role != "admin"
    )
    total_users = int((await db.scalar(total_users_stmt)) or 0)

    total_nodes_stmt = select(func.count(models.HubNode.id)).where(
        models.HubNode.is_banned.is_(False)
    )
    total_nodes = int((await db.scalar(total_nodes_stmt)) or 0)

    active_ex_stmt = select(func.distinct(models.HubTelemetryReport.exchange_id)).where(
        models.HubTelemetryReport.exchange_id.isnot(None),
        _live_trade_mode_filter(),
    )
    active_ex_res = await db.scalars(active_ex_stmt)
    active_exchanges = sorted([ex for ex in active_ex_res.all() if ex])

    cfg = await _get_active_mining_config(db)
    is_mining_enabled = bool(cfg.is_mining_enabled)

    # 2. Trade Mining KPIs in selected date range (only LIVE broker volume)
    trades_filter = [
        models.HubTelemetryReport.created_at >= dt_from,
        models.HubTelemetryReport.created_at <= dt_to,
        _live_trade_mode_filter(),
    ]

    stmt_kpi = select(
        func.count(models.HubTelemetryReport.id).label("total_trades"),
        func.sum(
            case(
                (models.HubTelemetryReport.verification_status == "VERIFIED", 1),
                else_=0,
            )
        ).label("verified_count"),
        func.sum(
            case(
                (models.HubTelemetryReport.verification_status == "PENDING", 1), else_=0
            )
        ).label("pending_count"),
        func.sum(
            case((models.HubTelemetryReport.verification_status == "ERROR", 1), else_=0)
        ).label("error_count"),
        func.sum(
            case(
                (
                    (models.HubTelemetryReport.is_mining_eligible.is_(False))
                    & (models.HubTelemetryReport.verification_status != "ERROR"),
                    1,
                ),
                else_=0,
            )
        ).label("gated_count"),
        func.sum(
            case(
                (
                    models.HubTelemetryReport.verification_status == "VERIFIED",
                    models.HubTelemetryReport.verified_volume_usdt,
                ),
                else_=0.0,
            )
        ).label("verified_volume"),
    ).where(*trades_filter)

    kpi_res = (await db.execute(stmt_kpi)).one()
    total_trades = int(kpi_res.total_trades or 0)
    verified_count = int(kpi_res.verified_count or 0)
    pending_count = int(kpi_res.pending_count or 0)
    error_count = int(kpi_res.error_count or 0)
    gated_count = int(kpi_res.gated_count or 0)
    total_verified_volume_usdt = round(float(kpi_res.verified_volume or 0.0), 2)
    verification_rate = (
        round((verified_count / total_trades * 100.0), 2) if total_trades > 0 else 0.0
    )

    # Total distributed DEPTH in date range
    stmt_dist = select(func.sum(models.MiningEpoch.total_distributed)).where(
        models.MiningEpoch.epoch_date >= effective_from,
        models.MiningEpoch.epoch_date <= effective_to,
    )
    dist_val = await db.scalar(stmt_dist)
    if dist_val is None or float(dist_val) == 0.0:
        stmt_ledger_dist = select(func.sum(models.MiningLedger.total_reward)).where(
            models.MiningLedger.epoch_date >= effective_from,
            models.MiningLedger.epoch_date <= effective_to,
        )
        dist_val = await db.scalar(stmt_ledger_dist)
    total_distributed_depth = round(float(dist_val or 0.0), 2)

    # 3. Epochs in range
    stmt_epochs = (
        select(models.MiningEpoch)
        .where(
            models.MiningEpoch.epoch_date >= effective_from,
            models.MiningEpoch.epoch_date <= effective_to,
        )
        .order_by(models.MiningEpoch.epoch_date.desc())
        .limit(60)
    )
    epochs_rows = (await db.execute(stmt_epochs)).scalars().all()
    epochs_items = [
        schemas.MiningEpochAnalyticsItem(
            epoch_date=ep.epoch_date,
            status="closed"
            if (ep.status in ("finalized", "closed") or ep.processed_at is not None)
            else (ep.status or "open"),
            daily_emission=float(ep.daily_emission or 0.0),
            total_rebate_pool=round(float(ep.total_rebate_pool or 0.0), 2),
            total_distributed=round(float(ep.total_distributed or 0.0), 2),
            participating_nodes=int(ep.participating_nodes or 0),
            processed_at=ep.processed_at,
        )
        for ep in epochs_rows
    ]

    # 4. Exchange breakdown & auto-discovery
    stmt_first_seen = (
        select(
            models.HubTelemetryReport.exchange_id,
            func.min(models.HubTelemetryReport.created_at).label("first_seen"),
        )
        .where(
            models.HubTelemetryReport.exchange_id.isnot(None),
            _live_trade_mode_filter(),
        )
        .group_by(models.HubTelemetryReport.exchange_id)
    )
    first_seen_rows = (await db.execute(stmt_first_seen)).all()
    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)

    def _to_utc_dt(val: Any) -> Optional[datetime]:
        if val is None:
            return None
        if isinstance(val, str):
            try:
                val = datetime.fromisoformat(val)
            except Exception:
                return None
        if isinstance(val, datetime):
            if val.tzinfo is None:
                return val.replace(tzinfo=timezone.utc)
            return val.astimezone(timezone.utc)
        return None

    new_exchanges = set()
    for row in first_seen_rows:
        if row.exchange_id and row.first_seen:
            dt_fs = _to_utc_dt(row.first_seen)
            if dt_fs and dt_fs >= seven_days_ago:
                new_exchanges.add(row.exchange_id)

    stmt_exchange = (
        select(
            models.HubTelemetryReport.exchange_id,
            func.count(models.HubTelemetryReport.id).label("trade_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "VERIFIED", 1),
                    else_=0,
                )
            ).label("verified_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "PENDING", 1),
                    else_=0,
                )
            ).label("pending_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "ERROR", 1),
                    else_=0,
                )
            ).label("error_count"),
            func.sum(models.HubTelemetryReport.trade_volume_usdt).label("total_volume"),
            func.sum(models.HubTelemetryReport.estimated_rebate_usdt).label(
                "estimated_rebate"
            ),
            func.sum(
                case(
                    (
                        models.HubTelemetryReport.verification_status == "VERIFIED",
                        models.HubTelemetryReport.estimated_rebate_usdt,
                    ),
                    else_=0.0,
                )
            ).label("verified_rebate"),
            func.sum(
                case(
                    (
                        models.HubTelemetryReport.verification_status == "VERIFIED",
                        models.HubTelemetryReport.verified_volume_usdt,
                    ),
                    else_=0.0,
                )
            ).label("verified_volume"),
        )
        .where(*trades_filter, models.HubTelemetryReport.exchange_id.isnot(None))
        .group_by(models.HubTelemetryReport.exchange_id)
    )
    exchange_rows = (await db.execute(stmt_exchange)).all()
    exchange_breakdown = []
    for row in exchange_rows:
        ex_id = row.exchange_id or "unknown"
        # Real exchange rebate is stored directly in verified telemetry reports (no synthetic formulas)
        verified_rebate = float(row.verified_rebate or 0.0)
        verified_vol = float(row.verified_volume or 0.0)

        v_count = int(row.verified_count or 0)
        t_count = int(row.trade_count or 0)
        est_reb = float(row.estimated_rebate or 0.0)

        exchange_breakdown.append(
            schemas.MiningExchangeBreakdownItem(
                exchange_id=ex_id,
                trade_count=t_count,
                verified_count=v_count,
                pending_count=int(row.pending_count or 0),
                error_count=int(row.error_count or 0),
                total_volume_usdt=round(float(row.total_volume or 0.0), 2),
                verified_volume_usdt=round(verified_vol, 2),
                estimated_rebate_usdt=round(est_reb, 2),
                verified_rebate_usdt=round(verified_rebate, 2),
                is_new=ex_id in new_exchanges,
            )
        )
    exchange_breakdown.sort(key=lambda x: x.total_volume_usdt, reverse=True)

    # 5. Node breakdown
    nodes_rows = (
        (
            await db.execute(
                select(models.HubNode)
                .where(models.HubNode.is_banned.is_(False))
                .order_by(models.HubNode.name.asc())
            )
        )
        .scalars()
        .all()
    )
    node_dict = {n.node_uuid: n for n in nodes_rows}

    stmt_node_trades = (
        select(
            models.HubTelemetryReport.node_uuid,
            func.count(models.HubTelemetryReport.id).label("trade_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "VERIFIED", 1),
                    else_=0,
                )
            ).label("verified_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "ERROR", 1),
                    else_=0,
                )
            ).label("error_count"),
            func.sum(models.HubTelemetryReport.trade_volume_usdt).label("total_volume"),
        )
        .where(*trades_filter, models.HubTelemetryReport.node_uuid.isnot(None))
        .group_by(models.HubTelemetryReport.node_uuid)
    )
    node_trades_rows = (await db.execute(stmt_node_trades)).all()
    node_trade_stats = {r.node_uuid: r for r in node_trades_rows}

    stmt_node_mined = (
        select(
            models.MiningLedger.node_uuid,
            func.sum(models.MiningLedger.total_reward).label("mined_depth"),
        )
        .where(
            models.MiningLedger.epoch_date >= effective_from,
            models.MiningLedger.epoch_date <= effective_to,
        )
        .group_by(models.MiningLedger.node_uuid)
    )
    mined_rows = (await db.execute(stmt_node_mined)).all()
    node_mined_map = {r.node_uuid: float(r.mined_depth or 0.0) for r in mined_rows}

    now_utc = datetime.now(timezone.utc)
    node_breakdown = []
    for node_uuid, node in node_dict.items():
        stats = node_trade_stats.get(node_uuid)
        mined = node_mined_map.get(node_uuid, float(node.total_mined or 0.0))
        is_online = False
        if node.last_ping:
            lp = _to_utc_dt(node.last_ping)
            if lp:
                is_online = (now_utc - lp).total_seconds() < 600
        node_breakdown.append(
            schemas.MiningNodeBreakdownItem(
                node_uuid=node_uuid,
                name=node.name or f"Node-{node_uuid[:8]}",
                trade_count=int(stats.trade_count or 0) if stats else 0,
                verified_count=int(stats.verified_count or 0) if stats else 0,
                error_count=int(stats.error_count or 0) if stats else 0,
                total_volume_usdt=round(float(stats.total_volume or 0.0), 2)
                if stats
                else 0.0,
                total_mined_depth=round(mined, 2),
                last_ping=node.last_ping,
                is_online=is_online,
            )
        )
    node_breakdown.sort(key=lambda x: x.total_volume_usdt, reverse=True)

    # 6. Daily trends for charts
    date_col = func.date(models.HubTelemetryReport.created_at).label("trade_date")
    stmt_daily = (
        select(
            date_col,
            models.HubTelemetryReport.exchange_id,
            func.count(models.HubTelemetryReport.id).label("trade_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "VERIFIED", 1),
                    else_=0,
                )
            ).label("verified_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "PENDING", 1),
                    else_=0,
                )
            ).label("pending_count"),
            func.sum(
                case(
                    (models.HubTelemetryReport.verification_status == "ERROR", 1),
                    else_=0,
                )
            ).label("error_count"),
            func.sum(models.HubTelemetryReport.trade_volume_usdt).label("total_volume"),
        )
        .where(*trades_filter)
        .group_by(date_col, models.HubTelemetryReport.exchange_id)
        .order_by(date_col.asc())
    )
    daily_rows = (await db.execute(stmt_daily)).all()
    daily_map = {}
    for row in daily_rows:
        d_str = str(row.trade_date)[:10]
        if d_str not in daily_map:
            daily_map[d_str] = {
                "date": d_str,
                "total_volume": 0.0,
                "trade_count": 0,
                "verified_count": 0,
                "pending_count": 0,
                "error_count": 0,
                "volume_by_exchange": {},
            }
        entry = daily_map[d_str]
        vol = float(row.total_volume or 0.0)
        entry["total_volume"] = round(entry["total_volume"] + vol, 2)
        entry["trade_count"] += int(row.trade_count or 0)
        entry["verified_count"] += int(row.verified_count or 0)
        entry["pending_count"] += int(row.pending_count or 0)
        entry["error_count"] += int(row.error_count or 0)
        if row.exchange_id:
            entry["volume_by_exchange"][row.exchange_id] = round(
                entry["volume_by_exchange"].get(row.exchange_id, 0.0) + vol, 2
            )
    daily_trends = [
        schemas.MiningDailyTrendItem(**v)
        for v in sorted(daily_map.values(), key=lambda x: x["date"])
    ]

    # 7. Epoch trends for charts
    stmt_ep_trends = (
        select(models.MiningEpoch)
        .where(
            models.MiningEpoch.epoch_date >= effective_from,
            models.MiningEpoch.epoch_date <= effective_to,
        )
        .order_by(models.MiningEpoch.epoch_date.asc())
    )
    ep_trends_rows = (await db.execute(stmt_ep_trends)).scalars().all()
    epoch_trends = [
        schemas.MiningEpochTrendItem(
            epoch_date=str(ep.epoch_date),
            daily_emission=float(ep.daily_emission or 0.0),
            total_distributed=round(float(ep.total_distributed or 0.0), 2),
            participating_nodes=int(ep.participating_nodes or 0),
            total_rebate_pool=round(float(ep.total_rebate_pool or 0.0), 2),
        )
        for ep in ep_trends_rows
    ]

    return schemas.MiningAnalyticsSummaryResponse(
        total_users=total_users,
        total_nodes=total_nodes,
        active_exchanges=active_exchanges,
        is_mining_enabled=is_mining_enabled,
        total_trades=total_trades,
        verified_count=verified_count,
        pending_count=pending_count,
        error_count=error_count,
        gated_count=gated_count,
        verification_rate=verification_rate,
        total_verified_volume_usdt=total_verified_volume_usdt,
        total_distributed_depth=total_distributed_depth,
        epochs=epochs_items,
        exchange_breakdown=exchange_breakdown,
        node_breakdown=node_breakdown,
        daily_trends=daily_trends,
        epoch_trends=epoch_trends,
    )


@router.get(
    "/mining/analytics/trades",
    response_model=schemas.MiningAnalyticsTradesResponse,
)
async def get_analytics_trades(
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    exchange: Optional[str] = None,
    status_filter: Optional[str] = None,
    search: Optional[str] = None,
    node_uuid: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint. Returns paginated trades from HubTelemetryReport with resolved node names
    and full verification details. Supports filtering by date range, exchange, status, node, and text search.
    """
    await _verify_hub_admin_access(authorization, db)

    conditions = [_live_trade_mode_filter()]
    if date_from:
        dt_from = datetime.combine(date_from, dt_time.min, tzinfo=timezone.utc)
        conditions.append(models.HubTelemetryReport.created_at >= dt_from)
    if date_to:
        dt_to = datetime.combine(date_to, dt_time.max, tzinfo=timezone.utc)
        conditions.append(models.HubTelemetryReport.created_at <= dt_to)
    if exchange and exchange != "ALL":
        conditions.append(models.HubTelemetryReport.exchange_id == exchange)
    if status_filter and status_filter != "ALL":
        if status_filter == "GATED":
            conditions.append(models.HubTelemetryReport.is_mining_eligible.is_(False))
            conditions.append(models.HubTelemetryReport.verification_status != "ERROR")
        else:
            conditions.append(
                models.HubTelemetryReport.verification_status == status_filter
            )
    if node_uuid:
        conditions.append(models.HubTelemetryReport.node_uuid == node_uuid)
    if search and search.strip():
        s = f"%{search.strip()}%"
        conditions.append(
            or_(
                models.HubTelemetryReport.symbol.ilike(s),
                models.HubTelemetryReport.broker_trade_id.ilike(s),
                models.HubTelemetryReport.node_uuid.ilike(s),
            )
        )

    stmt_count = select(func.count(models.HubTelemetryReport.id))
    if conditions:
        stmt_count = stmt_count.where(*conditions)
    total = int((await db.scalar(stmt_count)) or 0)

    offset = (page - 1) * limit
    stmt_trades = (
        select(models.HubTelemetryReport)
        .order_by(models.HubTelemetryReport.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    if conditions:
        stmt_trades = stmt_trades.where(*conditions)

    reports = (await db.execute(stmt_trades)).scalars().all()

    node_uuids = {r.node_uuid for r in reports if r.node_uuid}
    node_name_map = {}
    if node_uuids:
        nodes_res = (
            await db.execute(
                select(models.HubNode.node_uuid, models.HubNode.name).where(
                    models.HubNode.node_uuid.in_(node_uuids)
                )
            )
        ).all()
        node_name_map = {row.node_uuid: row.name for row in nodes_res}

    cfg = await _get_active_mining_config(db)

    items = []
    for r in reports:
        mult = _resolve_report_multiplier(cfg, r)
        items.append(
            schemas.MiningAnalyticsTradeItem(
                id=str(r.id),
                symbol=r.symbol,
                direction=r.direction,
                entry_price=float(r.entry_price or 0.0),
                exit_price=float(r.exit_price or 0.0),
                pnl_percent=r.pnl_percent,
                trade_duration_sec=r.trade_duration_sec,
                exit_reason=r.exit_reason,
                trade_mode=r.trade_mode,
                timeframe=r.timeframe,
                max_floating_profit=r.max_floating_profit,
                max_floating_loss=r.max_floating_loss,
                strategy_blocks=r.strategy_blocks or [],
                market_context=r.market_context or {},
                created_at=r.created_at,
                node_uuid=r.node_uuid,
                node_name=node_name_map.get(
                    r.node_uuid, f"Node-{r.node_uuid[:8]}" if r.node_uuid else "Unknown"
                ),
                source_node_uuid=r.source_node_uuid,
                exchange_id=r.exchange_id,
                market_type=r.market_type,
                broker_trade_id=r.broker_trade_id,
                close_broker_trade_ids=r.close_broker_trade_ids,
                entry_broker_trade_ids=r.entry_broker_trade_ids,
                trade_volume_usdt=r.trade_volume_usdt,
                estimated_rebate_usdt=r.estimated_rebate_usdt,
                score=r.score,
                is_verified=bool(r.is_verified),
                verification_status=r.verification_status or "PENDING",
                verified_at=r.verified_at,
                verified_volume_usdt=r.verified_volume_usdt,
                verification_error=r.verification_error,
                is_mining_eligible=bool(r.is_mining_eligible),
                mining_multiplier=round(float(mult or 1.0), 2),
                reward_tokens=float(r.reward_tokens or 0.0),
                epoch_date=r.epoch_date,
            )
        )

    import math

    total_pages = max(1, math.ceil(total / limit)) if total > 0 else 1

    return schemas.MiningAnalyticsTradesResponse(
        total=total,
        page=page,
        limit=limit,
        total_pages=total_pages,
        items=items,
    )


@router.post(
    "/telemetry/cleanup-ineligible",
    status_code=status.HTTP_200_OK,
)
async def cleanup_ineligible_telemetry_endpoint(
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint that purges testnet, demo, and ineligible exchange reports
    from HubTelemetryReport and recalculates LocalUserMiningStats.
    """
    await _verify_hub_admin_access(authorization, db)
    from scripts.cleanup_ineligible_telemetry import cleanup_ineligible_telemetry

    await cleanup_ineligible_telemetry()
    return {"status": "ok", "message": "Ineligible telemetry purged successfully."}


@router.post(
    "/nodes/designate-operator",
    status_code=status.HTTP_200_OK,
)
async def designate_operator_node(
    payload: schemas.HubNodeRegister,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint that explicitly marks a HubNode as the operator (root)
    node. Operator fees are credited to this node, never to an arbitrary first
    row of the table. Uses the same node secret as proof of ownership of the
    node being designated.
    """
    admin_key = None
    is_authorized = False

    if authorization and authorization.startswith("Bearer "):
        admin_key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and admin_key == HUB_ADMIN_API_KEY:
            is_authorized = True
        else:
            try:
                from .auth import get_current_user_from_token

                user = await get_current_user_from_token(admin_key, db)
                if user and user.role == "admin":
                    is_authorized = True
            except Exception:
                pass

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to designate operator node.",
        )

    try:
        secret_hash = hashlib.sha256(payload.node_secret.encode()).hexdigest()
        stmt = select(models.HubNode).where(
            models.HubNode.node_uuid == payload.node_uuid
        )
        res = await db.execute(stmt)
        node = res.scalars().first()
        if not node:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Node not registered.",
            )
        if node.secret_hash and node.secret_hash != secret_hash:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid node secret. Must provide the node's own secret.",
            )
        node.is_operator = True
        await db.commit()
        return {
            "status": "success",
            "message": f"Node {payload.node_uuid} is now the operator node.",
            "operator_node_uuid": node.node_uuid,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error designating operator node: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to designate operator node.",
        )


# --- Community Shared Memory Sync Endpoints ---


@router.get("/memory/community")
async def get_community_memories(
    symbol: Optional[str] = None,
    strategy_type: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
):
    """
    Returns anonymized community shared memories for federated nodes.
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    stmt = (
        select(models.AgentMemory)
        .where(models.AgentMemory.visibility == "community")
        .where(
            (models.AgentMemory.expires_at.is_(None))
            | (models.AgentMemory.expires_at > now)
        )
    )
    if symbol:
        stmt = stmt.where(
            (models.AgentMemory.symbol == symbol.upper())
            | (models.AgentMemory.symbol.is_(None))
            | (models.AgentMemory.memory_type == "rule")
        )
    if strategy_type:
        stmt = stmt.where(
            (models.AgentMemory.strategy_type == strategy_type.lower())
            | (models.AgentMemory.strategy_type.is_(None))
        )
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            stmt = stmt.where(models.AgentMemory.created_at >= since_dt)
        except Exception:
            pass

    stmt = stmt.order_by(
        models.AgentMemory.community_confirmations.desc(),
        models.AgentMemory.relevance_score.desc(),
        models.AgentMemory.created_at.desc(),
    ).limit(min(limit, 100))

    result = await db.execute(stmt)
    memories = result.scalars().all()

    items = []
    for m in memories:
        items.append(
            {
                "id": m.id,
                "memory_type": m.memory_type,
                "content": m.content,
                "tags": m.tags or [],
                "symbol": m.symbol,
                "strategy_type": m.strategy_type,
                "outcome": m.outcome,
                "confidence": m.confidence,
                "config_hash": m.config_hash,
                "community_confirmations": m.community_confirmations,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
        )
    return {"data": items, "count": len(items)}


@router.post("/memory/community/contribute", status_code=status.HTTP_201_CREATED)
async def contribute_community_memories(
    request: Request,
    payload: List[schemas.CommunityMemoryContribute],
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    x_node_secret: Optional[str] = Header(None, alias="X-Node-Secret"),
    x_node_signature: Optional[str] = Header(None, alias="X-Node-Signature"),
    x_timestamp: Optional[str] = Header(None, alias="X-Timestamp"),
    db: AsyncSession = Depends(get_db),
):
    """
    Submits verified backtest memories from a node to the Hub's community pool.
    """
    body_bytes = await request.body()
    auth_node = await _verify_node_signature(
        db,
        x_node_uuid,
        x_node_secret,
        x_node_signature,
        body_bytes,
        x_timestamp=x_timestamp,
    )

    import re
    from datetime import datetime, timezone, timedelta

    accepted = 0
    confirmed = 0

    for item in payload:
        # Hub quality gate check: trades >= 30, days >= 28, outcome == 'success'
        if item.outcome != "success":
            continue

        content = item.content or ""
        trades_match = re.search(r"trades[=:\s]+(\d+)", content, re.IGNORECASE)
        trades_count = int(trades_match.group(1)) if trades_match else 0

        days_match = re.search(r"days[=:\s]+(\d+)", content, re.IGNORECASE)
        backtest_days = int(days_match.group(1)) if days_match else 0

        if backtest_days == 0 and trades_count >= 30:
            backtest_days = 30

        if trades_count < 30 or backtest_days < 28:
            continue

        # Dedup / confirm check
        if item.config_hash:
            comm_stmt = select(models.AgentMemory).where(
                models.AgentMemory.visibility == "community",
                models.AgentMemory.config_hash == item.config_hash,
            )
            comm_res = await db.execute(comm_stmt)
            existing = comm_res.scalars().first()
            if existing:
                existing.community_confirmations = (
                    existing.community_confirmations or 0
                ) + 1
                existing.confidence = min(1.0, (existing.confidence or 0.8) + 0.05)
                confirmed += 1
                continue

        # Anonymize: ensure config is removed
        anonymized_content = content
        config_idx = anonymized_content.find(". Config: ")
        if config_idx != -1:
            anonymized_content = anonymized_content[:config_idx]

        new_mem = models.AgentMemory(
            user_id=1,  # System/Hub owner user
            memory_type=item.memory_type,
            content=anonymized_content,
            relevance_score=1.0,
            expires_at=datetime.now(timezone.utc) + timedelta(days=180),
            tags=item.tags or [],
            symbol=item.symbol,
            strategy_type=item.strategy_type,
            outcome=item.outcome,
            confidence=item.confidence,
            validated_count=1,
            config_hash=item.config_hash,
            visibility="community",
            source_node_uuid=auth_node.node_uuid,
            author_user_id=None,
            community_confirmations=1,
        )
        db.add(new_mem)
        accepted += 1

    await db.commit()
    return {
        "status": "success",
        "accepted": accepted,
        "confirmed": confirmed,
    }


# ==============================================================================
# UNIVERSAL PROMO & AIRDROP ENGINE ENDPOINTS
# ==============================================================================


async def _verify_admin_access_async(authorization: Optional[str], db: AsyncSession):
    is_authorized = False
    if authorization and authorization.startswith("Bearer "):
        key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and key == HUB_ADMIN_API_KEY:
            is_authorized = True
        else:
            try:
                from .auth import get_current_user_from_token

                user = await get_current_user_from_token(key, db)
                if user and user.role == "admin":
                    is_authorized = True
            except Exception:
                pass
    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin credentials required to manage promo campaigns.",
        )


async def _resolve_requesting_node(
    db: AsyncSession,
    x_node_uuid: Optional[str] = None,
    authorization: Optional[str] = None,
    node_uuid: Optional[str] = None,
) -> tuple[Optional[models.HubNode], Optional[models.User]]:
    current_user_obj = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
        try:
            from .auth import get_current_user_from_token

            current_user_obj = await get_current_user_from_token(token, db)
        except Exception:
            pass

    target_uuid = node_uuid or x_node_uuid
    if target_uuid:
        stmt = select(models.HubNode).where(models.HubNode.node_uuid == target_uuid)
        res = await db.execute(stmt)
        node = res.scalars().first()
        if node:
            return node, current_user_obj

    if current_user_obj:
        if current_user_obj.referral_code:
            stmt = select(models.HubNode).where(
                models.HubNode.node_referral_code == current_user_obj.referral_code
            )
            res = await db.execute(stmt)
            node = res.scalars().first()
            if node:
                return node, current_user_obj

        # NOTE: affiliate User.payout_address is deliberately NOT used here.
        # Only the MetaMask-bound wallet (exchange_settings / HubNode.wallet)
        # identifies mining nodes; payout belongs to affiliate payouts.

        cfg_stmt = select(models.AppConfig).where(
            models.AppConfig.user_id == current_user_obj.id
        )
        cfg_res = await db.execute(cfg_stmt)
        cfg = cfg_res.scalars().first()
        if cfg and cfg.exchange_settings:
            from bot_module.node_identity import primary_mining_node_uuid

            settings = cfg.exchange_settings
            m_uuid = primary_mining_node_uuid(settings)
            if m_uuid:
                stmt = select(models.HubNode).where(models.HubNode.node_uuid == m_uuid)
                res = await db.execute(stmt)
                node = res.scalars().first()
                if node:
                    return node, current_user_obj

    return None, current_user_obj


def _get_node_exchange_uid(
    node: Optional[models.HubNode], exchange_id: str
) -> Optional[str]:
    if not node:
        return None
    ex = exchange_id.lower()
    if "bitget" in ex:
        return node.bitget_uid
    elif "bybit" in ex:
        return node.bybit_uid
    elif "okx" in ex:
        return node.okx_uid
    elif "weex" in ex:
        return node.weex_uid
    return None


def _datetime_diff_days(dt: Optional[datetime]) -> int:
    if not dt:
        return 0
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (now - dt).days)


async def _lookup_user_exchange_uid(
    db: AsyncSession, user_id: int, exchange_id: str
) -> Optional[str]:
    ex = exchange_id.lower()
    stmt = select(models.AppConfig).where(models.AppConfig.user_id == user_id)
    res = await db.execute(stmt)
    cfg = res.scalars().first()
    if cfg and cfg.exchange_settings:
        ex_settings = cfg.exchange_settings.get(exchange_id) or {}
        uid = ex_settings.get(f"{exchange_id}_uid") or ex_settings.get("uid")
        if uid:
            return str(uid)
        for k, v in cfg.exchange_settings.items():
            if isinstance(v, dict) and ex in k.lower():
                var_uid = (
                    v.get(f"{exchange_id}_uid") or v.get(f"{k}_uid") or v.get("uid")
                )
                if var_uid:
                    return str(var_uid)

    # Attempt to auto-resolve UID via exchange API if keys exist in database
    try:
        from .routes import config as config_routes

        if "bitget" in ex:
            resolved = await config_routes.auto_resolve_bitget_uid(db, user_id)
            if resolved:
                return str(resolved)
        elif "bybit" in ex:
            resolved = await config_routes.auto_resolve_bybit_uid(db, user_id)
            if resolved:
                return str(resolved)
        elif "okx" in ex:
            resolved = await config_routes.auto_resolve_okx_uid(db, user_id)
            if resolved:
                return str(resolved)
        elif "weex" in ex:
            resolved = await config_routes.auto_resolve_weex_uid(db, user_id)
            if resolved:
                return str(resolved)
    except Exception as e:
        logger.debug(
            f"Failed to auto-resolve UID for user {user_id} on {exchange_id}: {e}"
        )

    return None


async def _resolve_user_promo_identity(
    db: AsyncSession,
    current_user_obj: Optional["models.User"],
    exchange_id: str,
) -> Dict[str, Any]:
    """Per-user promo identity: aggregates ALL nodes/keys of the user.

    Wallet semantics: ONLY the MetaMask-bound wallet counts
    (``AppConfig.exchange_settings.*.wallet_address`` + ``HubNode.wallet_address``
    written by ``/node/wallet/verify``). The affiliate ``User.payout_address``
    is unrelated to mining/promo and is deliberately ignored here.

    Returns dict with:
      - node_uuids: owned HubNode uuids (never чужые ноды)
      - uids: master-UIDs of this user on target exchange
      - primary_uid: main UID to display/bind claims
      - has_key / has_wallet: strictly per-user flags
      - wallet: normalized MetaMask address or None

    Volume, claims and key checks must use this — never the single
    requesting ``node`` resolved from ``X-Node-UUID``/``?node_uuid``,
    which may belong to another user (that was the cross-user leak).
    """
    empty: Dict[str, Any] = {
        "node_uuids": [],
        "uids": [],
        "primary_uid": None,
        "has_key": False,
        "has_wallet": False,
        "wallet": None,
    }
    if current_user_obj is None:
        return empty

    from sqlalchemy import func as _func

    is_universal = not exchange_id or exchange_id.lower().strip() in (
        "all",
        "universal",
        "*",
        "any",
    )
    ex_list = (
        [s.strip().lower() for s in (exchange_id or "").split(",") if s.strip()]
        if not is_universal
        else []
    )
    ex = ex_list[0] if len(ex_list) == 1 else (exchange_id or "all").lower().strip()

    # 1. AppConfig.exchange_settings: UIDs, mining_node_uuids, MetaMask wallets.
    settings_uids: List[str] = []
    mining_node_uuids: List[str] = []
    settings_wallets: List[str] = []
    try:
        cfg_stmt = select(models.AppConfig).where(
            models.AppConfig.user_id == current_user_obj.id
        )
        cfg_res = await db.execute(cfg_stmt)
        cfg = cfg_res.scalars().first()
        if cfg and cfg.exchange_settings:
            for k, v in cfg.exchange_settings.items():
                if not isinstance(v, dict):
                    continue
                m_uuid = v.get("mining_node_uuid")
                if m_uuid and str(m_uuid) not in mining_node_uuids:
                    mining_node_uuids.append(str(m_uuid))
                w_addr = v.get("wallet_address")
                if w_addr and str(w_addr).strip().lower() not in [
                    w.lower() for w in settings_wallets
                ]:
                    settings_wallets.append(str(w_addr).strip())
                if (
                    is_universal
                    or any(e in k.lower() or k.lower() in e for e in ex_list)
                    or (ex in k.lower() or k.lower() in ex)
                ):
                    for uid_key in (f"{exchange_id}_uid", f"{k}_uid", "uid"):
                        uid_val = v.get(uid_key)
                        if uid_val and str(uid_val) not in settings_uids:
                            settings_uids.append(str(uid_val))
            top_m = cfg.exchange_settings.get("mining_node_uuid")
            if top_m and str(top_m) not in mining_node_uuids:
                mining_node_uuids.append(str(top_m))
            top_w = cfg.exchange_settings.get("wallet_address")
            if top_w and str(top_w).strip().lower() not in [
                w.lower() for w in settings_wallets
            ]:
                settings_wallets.append(str(top_w).strip())
    except Exception as e:
        logger.debug(f"promo identity settings lookup failed: {e}")

    # 2. Auto-resolved UID via exchange API (user's own keys).
    if not is_universal and ex_list:
        for single_ex in ex_list:
            try:
                auto_uid = await _lookup_user_exchange_uid(
                    db, current_user_obj.id, single_ex
                )
                if auto_uid and str(auto_uid) not in settings_uids:
                    settings_uids.append(str(auto_uid))
            except Exception as e:
                logger.debug(f"promo identity auto-resolve failed for {single_ex}: {e}")

    known_uids: List[str] = []
    for u in settings_uids:
        if u and u not in known_uids:
            known_uids.append(u)

    # 3. Owned nodes: by referral_code / MetaMask wallets / mining_node_uuid.
    # UID-based discovery + UID collection run to a fixpoint (max 3 rounds):
    # a node found by UID may carry another UID linking a further node.
    node_uuids: List[str] = []
    uid_cols = []
    target_exchanges = (
        ex_list
        if ex_list
        else (["bitget", "bybit", "okx", "weex"] if is_universal else [ex])
    )
    for target_e in target_exchanges:
        if "bitget" in target_e and models.HubNode.bitget_uid not in uid_cols:
            uid_cols.append(models.HubNode.bitget_uid)
        if "bybit" in target_e and models.HubNode.bybit_uid not in uid_cols:
            uid_cols.append(models.HubNode.bybit_uid)
        if "okx" in target_e and models.HubNode.okx_uid not in uid_cols:
            uid_cols.append(models.HubNode.okx_uid)
        if "weex" in target_e and models.HubNode.weex_uid not in uid_cols:
            uid_cols.append(models.HubNode.weex_uid)

    try:
        if getattr(current_user_obj, "referral_code", None):
            r = await db.execute(
                select(models.HubNode.node_uuid).where(
                    models.HubNode.node_referral_code == current_user_obj.referral_code
                )
            )
            for nu in r.scalars().all():
                if nu and nu not in node_uuids:
                    node_uuids.append(nu)
        for sw in settings_wallets:
            w = await db.execute(
                select(models.HubNode.node_uuid).where(
                    _func.lower(models.HubNode.wallet_address) == _func.lower(sw)
                )
            )
            for nu in w.scalars().all():
                if nu and nu not in node_uuids:
                    node_uuids.append(nu)
        for m_uuid in mining_node_uuids:
            if m_uuid not in node_uuids:
                node_uuids.append(m_uuid)

        queried_uids: set = set()
        for _round in range(3):
            new_uids = [u for u in known_uids if u not in queried_uids]
            if uid_cols and new_uids:
                col_clauses = [col.in_(new_uids) for col in uid_cols]
                uq = await db.execute(
                    select(models.HubNode.node_uuid).where(
                        or_(*col_clauses) if len(col_clauses) > 1 else col_clauses[0]
                    )
                )
                for nu in uq.scalars().all():
                    if nu and nu not in node_uuids:
                        node_uuids.append(nu)
                queried_uids.update(new_uids)
            if not node_uuids or not uid_cols:
                break
            # Extra UIDs stored on owned nodes (user traded via another client).
            for col in uid_cols:
                nq = await db.execute(
                    select(col).where(models.HubNode.node_uuid.in_(node_uuids))
                )
                for uv in nq.scalars().all():
                    if uv and str(uv) not in known_uids:
                        known_uids.append(str(uv))
    except Exception as e:
        logger.debug(f"promo identity node lookup failed: {e}")

    # 5. MetaMask wallets on owned nodes (covers binds where settings row
    # is on another server sharing the same central DB).
    node_wallets: List[str] = []
    try:
        if node_uuids:
            wq = await db.execute(
                select(models.HubNode.wallet_address).where(
                    models.HubNode.node_uuid.in_(node_uuids),
                    models.HubNode.wallet_address.is_not(None),
                    models.HubNode.wallet_address != "",
                )
            )
            for wv in wq.scalars().all():
                if wv and str(wv).strip().lower() not in [
                    w.lower() for w in node_wallets
                ]:
                    node_wallets.append(str(wv).strip())
    except Exception as e:
        logger.debug(f"promo identity node-wallet lookup failed: {e}")

    # 6. Active API key strictly of this user.
    has_key_in_db = False
    try:
        if is_universal:
            kq = await db.execute(
                select(models.ApiKey.id)
                .where(
                    models.ApiKey.user_id == current_user_obj.id,
                    models.ApiKey.is_active == True,  # noqa: E712
                )
                .limit(1)
            )
        elif len(ex_list) > 1:
            key_guards = [
                _func.lower(models.ApiKey.exchange).like(f"%{e}%") for e in ex_list
            ]
            kq = await db.execute(
                select(models.ApiKey.id)
                .where(
                    models.ApiKey.user_id == current_user_obj.id,
                    models.ApiKey.is_active == True,  # noqa: E712
                    or_(*key_guards),
                )
                .limit(1)
            )
        else:
            kq = await db.execute(
                select(models.ApiKey.id)
                .where(
                    models.ApiKey.user_id == current_user_obj.id,
                    models.ApiKey.is_active == True,  # noqa: E712
                    _func.lower(models.ApiKey.exchange).like(f"%{ex}%"),
                )
                .limit(1)
            )
        has_key_in_db = kq.scalars().first() is not None
    except Exception as e:
        logger.debug(f"promo identity key lookup failed: {e}")

    wallet = (settings_wallets + node_wallets or [None])[0]
    # For universal or wallet-based identities, fallback to user-bound identifier
    if is_universal and not known_uids and (has_key_in_db or wallet):
        known_uids.append(f"user_{current_user_obj.id}")

    has_key = bool(has_key_in_db or known_uids)
    return {
        "node_uuids": node_uuids,
        "uids": known_uids,
        "primary_uid": known_uids[0] if known_uids else None,
        "has_key": has_key,
        "has_wallet": bool(wallet),
        "wallet": wallet,
    }


def _is_physical_node(
    node: Optional[models.HubNode], max_ping_age_hours: int = 48
) -> bool:
    """Checks whether a HubNode represents a real running physical server node in the network.

    A physical node:
    1. Must exist.
    2. Must have an IP address recorded (not empty, not localhost/127.0.0.1/::1).
    3. Must have an active heartbeat ping history (last_ping is not None).
    4. Must have been active recently (last_ping within max_ping_age_hours).

    The freshness gate is load-bearing for the central/physical volume
    split: every registered node (including plain wallet nodes) carries an
    IP + registration ping, so "ever pinged" would classify the whole
    network as physical and drain quest 1. A silent server is central
    until its next heartbeat — its earned volume waits in quest 1 instead
    of vanishing.
    """
    if not node:
        return False
    ip = (node.ip_address or "").strip().lower()
    if not ip or ip in ("127.0.0.1", "localhost", "none", "::1"):
        return False
    if not node.last_ping:
        return False
    now = datetime.now(timezone.utc)
    last_ping = node.last_ping
    if last_ping.tzinfo is None:
        last_ping = last_ping.replace(tzinfo=timezone.utc)
    if (now - last_ping).total_seconds() > max_ping_age_hours * 3600:
        return False
    return True


def _is_node_online(
    node: Optional[models.HubNode], max_ping_age_hours: int = 48
) -> bool:
    """Checks whether a physical node is online RIGHT NOW.

    Freshness gate only: last_ping within max_ping_age_hours. Never used
    for volume classification — only for honest UI ("server offline N
    days") and for the claim-time liveness requirement.
    """
    if not node:
        return False
    if not node.last_ping:
        return False
    now = datetime.now(timezone.utc)
    last_ping = node.last_ping
    if last_ping.tzinfo is None:
        last_ping = last_ping.replace(tzinfo=timezone.utc)
    if (now - last_ping).total_seconds() > max_ping_age_hours * 3600:
        return False
    return True


@router.get(
    "/promo/public-stats",
    response_model=schemas.PromoPublicStatsResponse,
)
async def get_promo_public_stats(
    db: AsyncSession = Depends(get_db),
):
    """Public stats for Bitget promo campaign (for landing page widgets).

    Returns all-time cumulative verified Bitget volume and claimed slots.
    Cached in Redis for 60 seconds to protect DB under high landing traffic.
    """
    CACHE_KEY = "promo:public_stats:bitget"
    CACHE_TTL_SEC = 60

    redis_client = None
    try:
        from .redis_client import get_redis_client

        redis_client = await get_redis_client()
        cached = await redis_client.get(CACHE_KEY)
        if cached:
            import json

            data = json.loads(cached)
            return schemas.PromoPublicStatsResponse(**data)
    except Exception as cache_err:
        logger.debug(f"Promo public stats cache lookup skipped/failed: {cache_err}")
        redis_client = None

    # 1. Active campaign config if exists
    camp_stmt = (
        select(models.PromoCampaign)
        .where(models.PromoCampaign.is_active == True)  # noqa: E712
        .order_by(models.PromoCampaign.created_at.desc())
    )
    camp_res = await db.execute(camp_stmt)
    campaign = camp_res.scalars().first()

    slots_genesis_total = 500
    slots_core_total = 150
    slots_apex_total = 25
    slots_web_total = 500
    slots_pro_total = 175
    start_iso = "2026-10-20T00:00:00Z"
    end_iso = "2026-11-20T00:00:00Z"

    if campaign and campaign.quests:
        quests_list = (
            campaign.quests if isinstance(campaign.quests, list) else [campaign.quests]
        )
        for q in quests_list:
            if not isinstance(q, dict):
                continue
            q_type = q.get("quest_type")
            token_id = q.get("nft_token_id")
            slots_val = q.get("total_slots")
            if slots_val is not None:
                try:
                    slots_num = int(slots_val)
                    if token_id == 0 or q_type in [
                        "telemetry_pass",
                        "genesis",
                        "genesis_pass",
                    ]:
                        slots_genesis_total = slots_num
                    elif token_id == 1 or q_type in [
                        "core",
                        "core_pass",
                        "core_syndicate",
                    ]:
                        slots_core_total = slots_num
                    elif token_id == 2 or q_type in [
                        "apex",
                        "apex_pass",
                        "apex_syndicate",
                    ]:
                        slots_apex_total = slots_num
                    elif q_type == "api_volume":
                        slots_web_total = slots_num
                        if not any(
                            isinstance(x, dict) and x.get("nft_token_id") == 0
                            for x in quests_list
                        ):
                            slots_genesis_total = slots_num
                        else:
                            slots_core_total = slots_num
                    elif q_type == "node_runner":
                        slots_pro_total = slots_num
                        if not any(
                            isinstance(x, dict) and x.get("nft_token_id") == 2
                            for x in quests_list
                        ):
                            slots_apex_total = slots_num
                except (ValueError, TypeError):
                    pass

        if campaign.ui_config:
            start_iso = campaign.ui_config.get("start_iso", start_iso)
            end_iso = campaign.ui_config.get("end_iso", end_iso)

    slots_total_supply = slots_genesis_total + slots_core_total + slots_apex_total

    # 2. Claimed slots across promo campaigns
    genesis_claims_stmt = select(func.count(models.PromoClaim.id)).where(
        models.PromoClaim.quest_type.in_(
            ["api_volume", "genesis", "genesis_pass", "web_quest"]
        ),
        models.PromoClaim.status != "rejected",
    )
    core_claims_stmt = select(func.count(models.PromoClaim.id)).where(
        models.PromoClaim.quest_type.in_(["core", "core_pass", "core_syndicate"]),
        models.PromoClaim.status != "rejected",
    )
    apex_claims_stmt = select(func.count(models.PromoClaim.id)).where(
        models.PromoClaim.quest_type.in_(
            ["apex", "apex_pass", "node_runner", "apex_syndicate"]
        ),
        models.PromoClaim.status != "rejected",
    )
    total_claims_stmt = select(func.count(models.PromoClaim.id)).where(
        models.PromoClaim.status != "rejected",
    )

    slots_genesis_taken = int((await db.execute(genesis_claims_stmt)).scalar() or 0)
    slots_core_taken = int((await db.execute(core_claims_stmt)).scalar() or 0)
    slots_apex_taken = int((await db.execute(apex_claims_stmt)).scalar() or 0)
    total_claims_taken = int((await db.execute(total_claims_stmt)).scalar() or 0)

    # Legacy mapping: web taken = genesis, pro taken = core + apex
    slots_web_taken = slots_genesis_taken
    slots_pro_taken = slots_core_taken + slots_apex_taken

    # If test claims exist under general/other quest types, ensure they count toward web/genesis slots:
    if slots_web_taken == 0 and slots_pro_taken == 0 and total_claims_taken > 0:
        slots_web_taken = total_claims_taken
        slots_genesis_taken = total_claims_taken

    slots_total_taken = slots_genesis_taken + slots_core_taken + slots_apex_taken

    # 3. Cumulative Bitget volume across ALL time:
    # A. From HubTelemetryReport (LIVE only, excluding paper trades)
    telem_stmt = select(
        func.coalesce(func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0)
    ).where(
        models.HubTelemetryReport.exchange_id.ilike("%bitget%"),
        models.HubTelemetryReport.verification_status != "REJECTED",
        _live_trade_mode_filter(),
    )
    telem_vol = float((await db.execute(telem_stmt)).scalar() or 0.0)

    # B. From PromoClaim (verified_volume on Bitget ONLY)
    claims_vol_stmt = (
        select(func.coalesce(func.sum(models.PromoClaim.verified_volume), 0.0))
        .join(
            models.PromoCampaign,
            models.PromoCampaign.id == models.PromoClaim.campaign_id,
        )
        .where(
            models.PromoClaim.status != "rejected",
            models.PromoCampaign.exchange_id.ilike("%bitget%"),
        )
    )
    claims_vol = float((await db.execute(claims_vol_stmt)).scalar() or 0.0)

    # C. From Trade table (LIVE trades executed via DepthSight on Bitget)
    trade_vol_stmt = (
        select(
            func.coalesce(
                func.sum(models.Trade.entry_price * models.Trade.quantity), 0.0
            )
        )
        .join(models.ApiKey, models.Trade.api_key_id == models.ApiKey.id)
        .where(
            models.ApiKey.exchange.ilike("%bitget%"),
            models.Trade.trade_mode == "LIVE",
        )
    )
    trade_vol = float((await db.execute(trade_vol_stmt)).scalar() or 0.0)

    total_volume_usdt = max(telem_vol, claims_vol, trade_vol)

    resp = schemas.PromoPublicStatsResponse(
        volume_usdt=total_volume_usdt,
        slots_web_taken=slots_web_taken,
        slots_pro_taken=slots_pro_taken,
        slots_web_total=slots_web_total,
        slots_pro_total=slots_pro_total,
        slots_genesis_taken=slots_genesis_taken,
        slots_genesis_total=slots_genesis_total,
        slots_core_taken=slots_core_taken,
        slots_core_total=slots_core_total,
        slots_apex_taken=slots_apex_taken,
        slots_apex_total=slots_apex_total,
        slots_total_taken=slots_total_taken,
        slots_total_supply=slots_total_supply,
        start_iso=start_iso,
        end_iso=end_iso,
        updated_at=datetime.now(timezone.utc),
    )

    if redis_client:
        try:
            payload_str = resp.model_dump_json(by_alias=False)
            await redis_client.setex(CACHE_KEY, CACHE_TTL_SEC, payload_str)
        except Exception as cache_write_err:
            logger.debug(
                f"Failed to set Redis cache for promo public stats: {cache_write_err}"
            )

    return resp


def _mask_wallet(addr: Optional[str]) -> str:
    if not addr or len(addr) < 10:
        return "0x????...????"
    clean = addr.strip()
    return f"{clean[:6]}...{clean[-4:]}"


PROMO_TIERS = [
    (15_000_000, 500.0),
    (30_000_000, 1000.0),
    (60_000_000, 2000.0),
    (80_000_000, 3000.0),
]


def _get_promo_tier_and_pool(volume: float) -> tuple[int, float]:
    tier = 0
    pool = 0.0
    for idx, (thresh, p) in enumerate(PROMO_TIERS, start=1):
        if volume >= thresh:
            tier = idx
            pool = p
    return tier, pool


def _get_rank_reward_share(rank: int) -> float:
    if rank == 1:
        return 20.0
    elif rank == 2:
        return 15.0
    elif rank == 3:
        return 10.0
    elif rank == 4:
        return 8.0
    elif rank == 5:
        return 5.0
    elif 6 <= rank <= 20:
        return round(42.0 / 15.0, 2)  # ~2.8%
    return 0.0


@router.get(
    "/promo/leaderboard",
    response_model=schemas.PromoLeaderboardResponse,
)
async def get_promo_leaderboard(
    authorization: Optional[str] = Header(None),
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    node_uuid: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Returns Top 20 participants ranked by verified Bitget futures volume.

    Only displays masked wallet addresses (0x1a...4b9c) for privacy.
    Includes current user rank and distance to Top 20 when authenticated.
    """
    CACHE_KEY = "promo:leaderboard:bitget:base"
    CACHE_TTL_SEC = 60

    redis_client = None
    cached_base = None
    try:
        from .redis_client import get_redis_client

        redis_client = await get_redis_client()
        cached_raw = await redis_client.get(CACHE_KEY)
        if cached_raw:
            import json

            cached_base = json.loads(cached_raw)
    except Exception as cache_err:
        logger.debug(f"Promo leaderboard cache lookup skipped/failed: {cache_err}")
        redis_client = None

    if cached_base is not None:
        total_volume_usdt = float(cached_base.get("total_volume_usdt", 0.0))
        tier_reached = int(cached_base.get("tier_reached", 0))
        unlocked_pool_usdt = float(cached_base.get("unlocked_pool_usdt", 0.0))
        sorted_wallets = cached_base.get("sorted_wallets", [])
    else:
        # 1. Fetch cumulative volumes per wallet
        # A. From HubTelemetryReport joined with HubNode
        telem_stmt = (
            select(
                models.HubNode.wallet_address,
                func.coalesce(
                    func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0
                ).label("vol"),
            )
            .join(
                models.HubTelemetryReport,
                models.HubTelemetryReport.node_uuid == models.HubNode.node_uuid,
            )
            .where(
                models.HubNode.wallet_address.is_not(None),
                models.HubTelemetryReport.exchange_id.ilike("%bitget%"),
                models.HubTelemetryReport.verification_status != "REJECTED",
                _live_trade_mode_filter(),
            )
            .group_by(models.HubNode.wallet_address)
        )
        telem_res = await db.execute(telem_stmt)
        wallet_volumes: Dict[str, float] = {}
        for w, v in telem_res.all():
            if w and v:
                clean_w = str(w).strip().lower()
                wallet_volumes[clean_w] = max(
                    wallet_volumes.get(clean_w, 0.0), float(v)
                )

        # B. From PromoClaim (verified volumes on Bitget ONLY)
        claims_stmt = (
            select(
                models.PromoClaim.wallet_address,
                func.coalesce(func.sum(models.PromoClaim.verified_volume), 0.0).label(
                    "vol"
                ),
            )
            .join(
                models.PromoCampaign,
                models.PromoCampaign.id == models.PromoClaim.campaign_id,
            )
            .where(
                models.PromoClaim.wallet_address.is_not(None),
                models.PromoClaim.status != "rejected",
                models.PromoCampaign.exchange_id.ilike("%bitget%"),
            )
            .group_by(models.PromoClaim.wallet_address)
        )
        claims_res = await db.execute(claims_stmt)
        for w, v in claims_res.all():
            if w and v:
                clean_w = str(w).strip().lower()
                wallet_volumes[clean_w] = max(
                    wallet_volumes.get(clean_w, 0.0), float(v)
                )

        # C. Total volume across campaign
        telem_all_stmt = select(
            func.coalesce(func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0)
        ).where(
            models.HubTelemetryReport.exchange_id.ilike("%bitget%"),
            models.HubTelemetryReport.verification_status != "REJECTED",
            _live_trade_mode_filter(),
        )
        telem_vol_all = float((await db.execute(telem_all_stmt)).scalar() or 0.0)
        sum_wallet_vol = sum(wallet_volumes.values())
        total_volume_usdt = max(telem_vol_all, sum_wallet_vol)

        tier_reached, unlocked_pool_usdt = _get_promo_tier_and_pool(total_volume_usdt)

        # Sort wallets descending by volume
        sorted_wallets = sorted(
            [{"wallet": w, "volume": v} for w, v in wallet_volumes.items()],
            key=lambda item: item["volume"],
            reverse=True,
        )

        if redis_client:
            try:
                import json

                payload_to_cache = {
                    "total_volume_usdt": total_volume_usdt,
                    "tier_reached": tier_reached,
                    "unlocked_pool_usdt": unlocked_pool_usdt,
                    "sorted_wallets": sorted_wallets,
                }
                await redis_client.setex(
                    CACHE_KEY, CACHE_TTL_SEC, json.dumps(payload_to_cache)
                )
            except Exception as cache_write_err:
                logger.debug(
                    f"Failed to set Redis cache for promo leaderboard: {cache_write_err}"
                )

    # 2. Resolve requesting user/node if authenticated
    user_wallet: Optional[str] = None
    try:
        node, current_user_obj = await _resolve_requesting_node(
            db,
            x_node_uuid=x_node_uuid,
            authorization=authorization,
            node_uuid=node_uuid,
        )
        if current_user_obj:
            user_identity = await _resolve_user_promo_identity(
                db, current_user_obj, exchange_id="bitget"
            )
            raw_w = user_identity.get("wallet")
            if raw_w:
                user_wallet = str(raw_w).strip().lower()
        if not user_wallet and node and node.wallet_address:
            user_wallet = str(node.wallet_address).strip().lower()
    except Exception as e:
        logger.debug(f"Failed to resolve requesting user for leaderboard: {e}")

    # 3. Format Top 20 entries
    top_entries: List[schemas.PromoLeaderboardEntry] = []
    user_entry: Optional[schemas.PromoLeaderboardEntry] = None
    user_found_in_top = False
    display_pool = max(unlocked_pool_usdt, 500.0)

    for idx, item in enumerate(sorted_wallets[:20], start=1):
        w = item["wallet"]
        vol = float(item["volume"])
        is_user = bool(user_wallet and w == user_wallet)
        if is_user:
            user_found_in_top = True
        share_pct = _get_rank_reward_share(idx)
        # Eligibility requirement: volume >= 1000 USDT to receive share
        est_reward = (
            round(display_pool * (share_pct / 100.0), 2) if vol >= 1000.0 else 0.0
        )
        entry = schemas.PromoLeaderboardEntry(
            rank=idx,
            wallet_address=_mask_wallet(w),
            volume_usdt=round(vol, 2),
            reward_share_pct=share_pct,
            estimated_reward_usdt=est_reward,
            is_current_user=is_user,
        )
        top_entries.append(entry)
        if is_user:
            user_entry = entry

    # 4. Handle user ranking if outside top 20 or not in list
    volume_to_top20: Optional[float] = None
    if user_wallet:
        if not user_found_in_top:
            user_rank = None
            user_vol = 0.0
            for idx, item in enumerate(sorted_wallets, start=1):
                if item["wallet"] == user_wallet:
                    user_rank = idx
                    user_vol = float(item["volume"])
                    break

            if user_rank is None:
                user_rank = len(sorted_wallets) + 1
                user_vol = 0.0

            user_entry = schemas.PromoLeaderboardEntry(
                rank=user_rank,
                wallet_address=_mask_wallet(user_wallet),
                volume_usdt=round(user_vol, 2),
                reward_share_pct=0.0,
                estimated_reward_usdt=0.0,
                is_current_user=True,
            )

            # Distance to Top 20 threshold
            if len(top_entries) >= 20:
                threshold_vol = top_entries[-1].volume_usdt
                volume_to_top20 = max(0.0, round(threshold_vol - user_vol + 1.0, 2))
            else:
                volume_to_top20 = max(0.0, round(1000.0 - user_vol, 2))
        else:
            volume_to_top20 = 0.0

    return schemas.PromoLeaderboardResponse(
        top=top_entries,
        total_participants=len(sorted_wallets),
        unlocked_pool_usdt=unlocked_pool_usdt,
        total_volume_usdt=round(total_volume_usdt, 2),
        tier_reached=tier_reached,
        min_volume_threshold=1000.0,
        my_entry=user_entry,
        volume_to_top20=volume_to_top20,
        updated_at=datetime.now(timezone.utc),
    )


@router.get("/promo/status", response_model=schemas.PromoStatusResponse)
async def get_promo_status(
    authorization: Optional[str] = Header(None),
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    node_uuid: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Returns current active promo campaign details, slot limits, and per-quest progress

    for the requesting node or user.
    """
    node, current_user_obj = await _resolve_requesting_node(
        db, x_node_uuid=x_node_uuid, authorization=authorization, node_uuid=node_uuid
    )

    is_admin = False
    if authorization and authorization.startswith("Bearer "):
        key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and key == HUB_ADMIN_API_KEY:
            is_admin = True
        elif current_user_obj and current_user_obj.role == "admin":
            is_admin = True

    # 1. Fetch active campaign
    stmt = (
        select(models.PromoCampaign)
        .where(models.PromoCampaign.is_active == True)  # noqa: E712
        .order_by(models.PromoCampaign.created_at.desc())
    )
    res = await db.execute(stmt)
    campaign = res.scalars().first()

    if not campaign:
        return schemas.PromoStatusResponse(has_active_campaign=False)

    # If admin_only is enabled and caller is not admin, hide campaign
    if campaign.admin_only and not is_admin:
        return schemas.PromoStatusResponse(has_active_campaign=False)

    is_admin_preview = bool(campaign.admin_only and is_admin)

    # 2. Per-user identity: aggregate ALL nodes/keys of this user.
    # The single `node` from X-Node-UUID/?node_uuid is NOT trusted for
    # personal data — it may belong to another user.
    target_exchange = campaign.exchange_id or "bitget"
    identity = await _resolve_user_promo_identity(db, current_user_obj, target_exchange)
    user_node_uuids: List[str] = identity["node_uuids"]
    user_uids: List[str] = identity["uids"]
    exchange_uid: Optional[str] = identity["primary_uid"]
    has_key = bool(identity["has_key"])
    has_wallet = bool(identity["has_wallet"])

    # Legacy fallback: an explicitly passed node context is honored only
    # when the user has no owned identity at all (no nodes, UIDs, keys or
    # wallet — e.g. node-credential flows / first binding). It is never
    # merged into someone else's data.
    if (
        not user_node_uuids
        and not user_uids
        and not has_key
        and not has_wallet
        and node is not None
    ):
        user_node_uuids = [node.node_uuid]
        node_uid_legacy = _get_node_exchange_uid(node, target_exchange)
        if node_uid_legacy:
            user_uids = [str(node_uid_legacy)]
            exchange_uid = str(node_uid_legacy)
            has_key = True
        if node.wallet_address:
            has_wallet = True

    # 3. Volumes are split by context:
    #  - non-physical nodes (central hub, personal wallet node) feed quest 1,
    #  - physical server nodes feed quest 2.
    # A trade mined THROUGH a physical server (source_node_uuid) counts as
    # physical-server volume even when attributed to the wallet node, so the
    # split never strands volume earned on the user's own server.
    from sqlalchemy import func

    quests_cfg = campaign.quests or []
    if isinstance(quests_cfg, dict):
        quests_cfg = [quests_cfg]

    def _quest_sort_key(q):
        if not isinstance(q, dict):
            return 999
        tid = q.get("nft_token_id")
        if tid is not None:
            try:
                return int(tid)
            except (ValueError, TypeError):
                pass
        qt = q.get("quest_type")
        if qt == "telemetry_pass":
            return 0
        if qt == "api_volume":
            return 1
        if qt == "node_runner":
            return 2
        return int(q.get("reward") or 999)

    quests_cfg = sorted(quests_cfg, key=_quest_sort_key)

    owned_nodes: List[models.HubNode] = []
    if user_node_uuids:
        try:
            owned_res = await db.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid.in_(user_node_uuids)
                )
            )
            owned_nodes = list(owned_res.scalars().all())
        except Exception as e:
            logger.debug(f"promo owned nodes lookup failed: {e}")

    physical_uuids = [n.node_uuid for n in owned_nodes if _is_physical_node(n)]
    central_uuids = [
        n.node_uuid for n in owned_nodes if n.node_uuid not in physical_uuids
    ]
    # Nodes referenced by uuid but missing from DB (e.g. mining_node_uuid not
    # yet registered) count as central context so their future volume lands
    # in quest 1, never leaking into quest 2.
    for nu in user_node_uuids:
        if nu not in physical_uuids and nu not in central_uuids:
            central_uuids.append(nu)

    is_universal_exchange = not target_exchange or target_exchange.lower().strip() in (
        "all",
        "universal",
        "*",
        "any",
    )
    exchange_guard = []
    if not is_universal_exchange:
        ex_items = [e.strip().lower() for e in target_exchange.split(",") if e.strip()]
        if len(ex_items) > 1:
            exchange_guard = [
                or_(
                    *[
                        models.HubTelemetryReport.exchange_id.ilike(f"%{e}%")
                        for e in ex_items
                    ]
                )
            ]
        elif len(ex_items) == 1:
            exchange_guard = [
                models.HubTelemetryReport.exchange_id.ilike(f"%{ex_items[0]}%")
            ]

    async def _sum_volumes(
        uuids: List[str], exclude_source_uuids: Optional[List[str]] = None
    ) -> tuple:
        # Volume mined THROUGH one of these nodes counts too: a trade
        # attributed to the wallet node but sourced from the physical server
        # (source_node_uuid) is physical-server volume, not central.
        # Conversely the central context excludes trades sourced from the
        # excluded (physical) nodes so one trade never feeds both quests.
        # Paper trades never count (practice fills, not broker volume).
        if not uuids:
            return 0.0, 0.0
        source_guard = (
            [
                or_(
                    models.HubTelemetryReport.source_node_uuid.is_(None),
                    models.HubTelemetryReport.source_node_uuid.not_in(
                        exclude_source_uuids
                    ),
                )
            ]
            if exclude_source_uuids
            else []
        )
        total_stmt = select(
            func.coalesce(func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0)
        ).where(
            or_(
                models.HubTelemetryReport.node_uuid.in_(uuids),
                models.HubTelemetryReport.source_node_uuid.in_(uuids),
            ),
            *exchange_guard,
            models.HubTelemetryReport.verification_status != "REJECTED",
            _live_trade_mode_filter(),
            *source_guard,
        )
        verified_stmt = select(
            func.coalesce(func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0)
        ).where(
            or_(
                models.HubTelemetryReport.node_uuid.in_(uuids),
                models.HubTelemetryReport.source_node_uuid.in_(uuids),
            ),
            *exchange_guard,
            models.HubTelemetryReport.verification_status == "VERIFIED",
            _live_trade_mode_filter(),
            *source_guard,
        )
        total_r = await db.execute(total_stmt)
        verified_r = await db.execute(verified_stmt)
        return float(total_r.scalar() or 0.0), float(verified_r.scalar() or 0.0)

    central_total, central_verified = await _sum_volumes(
        central_uuids, exclude_source_uuids=physical_uuids
    )
    physical_total, physical_verified = await _sum_volumes(physical_uuids)

    async def _has_recent_trade(window_days: int) -> bool:
        # Activity = ANY non-rejected LIVE trade attributed to OR sourced
        # from a physical node inside the quest's own window. Paper fills
        # prove nothing about the server. Broker verification gates the
        # VOLUME threshold separately — activity must not wait for it.
        if not physical_uuids:
            return False
        try:
            window_days = max(1, int(window_days))
        except (TypeError, ValueError):
            window_days = 7
        window_ago = datetime.now(timezone.utc) - timedelta(days=window_days)
        trade_stmt = (
            select(models.HubTelemetryReport.id)
            .where(
                or_(
                    models.HubTelemetryReport.node_uuid.in_(physical_uuids),
                    models.HubTelemetryReport.source_node_uuid.in_(physical_uuids),
                ),
                *exchange_guard,
                models.HubTelemetryReport.verification_status != "REJECTED",
                _live_trade_mode_filter(),
                models.HubTelemetryReport.created_at >= window_ago,
            )
            .limit(1)
        )
        trade_res = await db.execute(trade_stmt)
        return trade_res.scalars().first() is not None

    # Owned physical nodes (for node_runner quest): oldest physical wins,
    # so quest 1 done on central hub doesn't block quest 2 from own server.
    physical_node: Optional[models.HubNode] = None
    physical_cands = [n for n in owned_nodes if _is_physical_node(n)]
    if physical_cands:

        def _age_days(n: models.HubNode) -> int:
            return _datetime_diff_days(getattr(n, "created_at", None))

        physical_node = max(physical_cands, key=_age_days)

    # 4. Resolve all user claims across this campaign
    user_claims_by_type: Dict[str, models.PromoClaim] = {}
    legacy_wallet = None
    if (
        not identity["node_uuids"]
        and not identity["uids"]
        and not identity["has_key"]
        and not identity["has_wallet"]
        and node is not None
    ):
        legacy_wallet = getattr(node, "wallet_address", None) or None
    claim_wallet = identity["wallet"] or legacy_wallet

    user_claim_filters = []
    if user_uids:
        for u in user_uids:
            user_claim_filters.append(models.PromoClaim.exchange_uid == str(u))
    if claim_wallet:
        user_claim_filters.append(
            func.lower(models.PromoClaim.wallet_address) == func.lower(claim_wallet)
        )

    if user_claim_filters:
        claims_stmt = select(models.PromoClaim).where(
            models.PromoClaim.campaign_id == campaign.id,
            or_(*user_claim_filters),
        )
        claims_res = await db.execute(claims_stmt)
        for cl in claims_res.scalars().all():
            user_claims_by_type[cl.quest_type] = cl

    # 5. Compute per-quest progress
    quests_progress = []

    for q in quests_cfg:
        q_type = q.get("quest_type", "api_volume")
        q_title = q.get("title", "Bitget Quest")
        q_desc = q.get("description", "")
        q_reward = float(q.get("reward", 5000.0))
        q_total_slots = int(q.get("total_slots", 1000))
        q_vol_threshold = float(q.get("volume_threshold", 1000.0))

        slot_count_stmt = select(func.count(models.PromoClaim.id)).where(
            models.PromoClaim.campaign_id == campaign.id,
            models.PromoClaim.quest_type == q_type,
        )
        slot_res = await db.execute(slot_count_stmt)
        claimed_slots = int(slot_res.scalar() or 0)
        remaining_slots = max(0, q_total_slots - claimed_slots)

        is_claimed = q_type in user_claims_by_type

        # Per-quest volume context:
        # node_runner counts physical-server volume only.
        # Non-node quests count central (non-physical) volume.
        # Before claiming, volume counts toward all non-node quests simultaneously
        # (allowing a user to complete Quest 2 directly and skip Quest 1).
        # When a non-node quest is claimed, its required threshold is consumed:
        # the claimed quest stops/caps at its threshold, and other non-node
        # quests count the remaining volume exceeding the consumed threshold.
        if q_type == "node_runner":
            if is_claimed:
                total_volume = min(physical_total, q_vol_threshold)
                verified_volume = min(physical_verified, q_vol_threshold)
            else:
                total_volume = physical_total
                verified_volume = physical_verified
        else:
            if is_claimed:
                total_volume = min(central_total, q_vol_threshold)
                verified_volume = min(central_verified, q_vol_threshold)
            else:
                consumed_central_vol = sum(
                    float(other_q.get("volume_threshold", 0.0))
                    for other_q in quests_cfg
                    if other_q.get("quest_type") != "node_runner"
                    and other_q.get("quest_type") != q_type
                    and other_q.get("quest_type") in user_claims_by_type
                )
                total_volume = max(0.0, central_total - consumed_central_vol)
                verified_volume = max(0.0, central_verified - consumed_central_vol)

        vol_met = verified_volume >= q_vol_threshold
        total_vol_met = total_volume >= q_vol_threshold
        is_volume_verifying = total_vol_met and not vol_met
        all_met = False

        reqs: Dict[str, Any] = {
            "has_exchange_key": has_key,
            "hasExchangeKey": has_key,
            "exchange_uid": exchange_uid,
            "exchangeUid": exchange_uid,
            "is_master_account": True,
            "isMasterAccount": True,
            "has_wallet": has_wallet,
            "hasWallet": has_wallet,
            "verified_volume": verified_volume,
            "verifiedVolume": verified_volume,
            "total_volume": total_volume,
            "totalVolume": total_volume,
            "current_volume": total_volume,
            "currentVolume": total_volume,
            "volume_threshold": q_vol_threshold,
            "volumeThreshold": q_vol_threshold,
            "is_volume_verified": vol_met,
            "isVolumeVerified": vol_met,
            "is_volume_verifying": is_volume_verifying,
            "isVolumeVerifying": is_volume_verifying,
            "linked_uids": user_uids,
            "linkedUidCount": len(user_uids),
            "linked_node_count": len(user_node_uuids),
            "linkedNodeCount": len(user_node_uuids),
            "volume_context": "physical" if q_type == "node_runner" else "central",
            "volumeContext": "physical" if q_type == "node_runner" else "central",
        }

        if q_type == "api_volume":
            all_met = (
                has_key
                and vol_met
                and has_wallet
                and (remaining_slots > 0 or is_claimed)
            )
        elif q_type == "node_runner":
            min_age = int(q.get("min_node_age_days", 14))
            try:
                trade_window = max(1, int(q.get("trade_window_days", 7)))
            except (TypeError, ValueError):
                trade_window = 7
            is_physical = physical_node is not None
            # Liveness is reported separately from sticky physicality: an
            # offline server keeps its volume/Age state, the UI shows
            # "offline" instead of zeroing the card (quest-2 "$0" bug).
            is_online = _is_node_online(physical_node) if physical_node else False
            physical_node_age = (
                _datetime_diff_days(physical_node.created_at) if physical_node else 0
            )
            reqs["is_physical_node"] = is_physical
            reqs["isPhysicalNode"] = is_physical
            reqs["is_online_now"] = is_online
            reqs["isOnlineNow"] = is_online
            reqs["node_age_days"] = physical_node_age
            reqs["nodeAgeDays"] = physical_node_age
            reqs["min_node_age_days"] = min_age
            reqs["minNodeAgeDays"] = min_age
            reqs["trade_window_days"] = trade_window
            reqs["tradeWindowDays"] = trade_window
            recent_trade_exists = await _has_recent_trade(trade_window)
            reqs["has_active_mining"] = recent_trade_exists
            reqs["hasActiveMining"] = recent_trade_exists

            # Note: liveness for CLAIM stays on the activity window
            # (recent_trade_exists), not on the heartbeat — trades are the
            # proof of mining. is_online is UI-only honesty ("offline" badge
            # instead of a zeroed card).
            all_met = (
                has_key
                and vol_met
                and is_physical
                and has_wallet
                and (physical_node_age >= min_age)
                and recent_trade_exists
                and (remaining_slots > 0 or is_claimed)
            )
        else:
            all_met = (
                has_key
                and vol_met
                and has_wallet
                and (remaining_slots > 0 or is_claimed)
            )

        quests_progress.append(
            schemas.PromoQuestProgress(
                quest_type=q_type,
                title=q_title,
                description=q_desc,
                reward=q_reward,
                total_slots=q_total_slots,
                claimed_slots=claimed_slots,
                remaining_slots=remaining_slots,
                is_claimed=is_claimed,
                requirements=reqs,
                all_requirements_met=all_met and not is_claimed,
                reward_type=q.get("reward_type", "token"),
                nft_contract_address=q.get("nft_contract_address"),
                nft_chain_id=q.get("nft_chain_id", 42161),
                nft_token_id=q.get("nft_token_id"),
                nft_name=q.get("nft_name"),
                nft_image_url=q.get("nft_image_url"),
                nft_multiplier=q.get("nft_multiplier"),
                nft_nominal=q.get("nft_nominal"),
                nft_max_supply=q.get("nft_max_supply"),
                nft_color_theme=q.get("nft_color_theme") or q.get("color_theme"),
            )
        )

    remaining_pool = max(0.0, float(campaign.total_pool) - float(campaign.distributed))

    return schemas.PromoStatusResponse(
        has_active_campaign=True,
        campaign_id=campaign.id,
        campaign_name=campaign.name,
        description=campaign.description,
        exchange_id=campaign.exchange_id,
        is_active=campaign.is_active,
        is_admin_preview=is_admin_preview,
        total_pool=float(campaign.total_pool),
        distributed=float(campaign.distributed),
        remaining_pool=remaining_pool,
        quests=quests_progress,
        ui_config=campaign.ui_config or {},
    )


@router.post("/promo/claim", response_model=schemas.PromoClaimResponse)
@limiter.limit(get_limit_value("promo_claim"))
async def claim_promo_quest(
    payload: schemas.PromoClaimRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    x_node_uuid: Optional[str] = Header(None, alias="X-Node-UUID"),
    node_uuid: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Processes a quest claim: validates server-side requirements, prevents duplicate claims,

    atomically increments distributed tokens, and credits tokens to the node.
    """
    stmt = select(models.PromoCampaign).where(
        models.PromoCampaign.id == payload.campaign_id
    )
    try:
        bind = db.get_bind()
        if bind and getattr(bind.dialect, "name", "") == "postgresql":
            stmt = stmt.with_for_update()
    except Exception:
        pass
    res = await db.execute(stmt)
    campaign = res.scalars().first()
    if not campaign:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Promo campaign not found."
        )

    node, current_user_obj = await _resolve_requesting_node(
        db, x_node_uuid=x_node_uuid, authorization=authorization, node_uuid=node_uuid
    )
    if not node and not current_user_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No registered node found for this connection. Please connect or bind your node.",
        )

    is_admin = False
    if authorization and authorization.startswith("Bearer "):
        key = authorization.split(" ")[1]
        if HUB_ADMIN_API_KEY and key == HUB_ADMIN_API_KEY:
            is_admin = True
        elif current_user_obj and current_user_obj.role == "admin":
            is_admin = True

    if campaign.admin_only and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This promo campaign is in preview mode.",
        )

    if not campaign.is_active and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Promo campaign is not active.",
        )

    # Find quest
    quests_cfg = campaign.quests or []
    target_quest = next(
        (q for q in quests_cfg if q.get("quest_type") == payload.quest_type), None
    )
    if not target_quest:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Quest '{payload.quest_type}' not found in campaign.",
        )

    reward = float(target_quest.get("reward", 5000.0))
    vol_threshold = float(target_quest.get("volume_threshold", 1000.0))
    target_exchange = campaign.exchange_id or "bitget"
    # Per-user identity (never trust a чужой X-Node-UUID for personal data).
    identity = await _resolve_user_promo_identity(db, current_user_obj, target_exchange)
    user_node_uuids: List[str] = list(identity["node_uuids"])
    user_uids: List[str] = list(identity["uids"])

    # Legacy fallback: explicit node context is honored only when the user
    # has no owned identity at all (no nodes, UIDs, keys or wallet —
    # node-credential flows / first binding). Never merged into someone else.
    legacy_node_used = False
    if (
        not user_node_uuids
        and not user_uids
        and not identity["has_key"]
        and not identity["has_wallet"]
        and node is not None
    ):
        if node.node_uuid not in user_node_uuids:
            user_node_uuids.append(node.node_uuid)
        node_uid_legacy = _get_node_exchange_uid(node, target_exchange)
        if node_uid_legacy and str(node_uid_legacy) not in user_uids:
            user_uids.append(str(node_uid_legacy))
        legacy_node_used = True

    exchange_uid = user_uids[0] if user_uids else None
    if not exchange_uid:
        is_univ = not target_exchange or target_exchange.lower().strip() in (
            "all",
            "universal",
            "*",
            "any",
        )
        is_multi = (
            len([e.strip() for e in (target_exchange or "").split(",") if e.strip()])
            > 1
        )
        if (is_univ or is_multi or "hyperliquid" in target_exchange.lower()) and (
            identity["has_key"] or identity["has_wallet"] or current_user_obj
        ):
            wallet_candidate = identity["wallet"] or (
                node.wallet_address if node else None
            )
            exchange_uid = (
                f"user_{current_user_obj.id}"
                if current_user_obj
                else f"wallet_{wallet_candidate}"
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No {target_exchange.upper()} UID found. Please connect your {target_exchange.upper()} API key.",
            )

    master_uid = str(exchange_uid).strip().lower()

    # Quest volume context: api_volume counts central (non-physical) volume
    # only, node_runner counts physical-server volume only — including trades
    # mined THROUGH the physical server (source_node_uuid), even when
    # attributed to the wallet node.
    from sqlalchemy import func

    is_universal_exchange = not target_exchange or target_exchange.lower().strip() in (
        "all",
        "universal",
        "*",
        "any",
    )
    exchange_guard = []
    if not is_universal_exchange:
        ex_items = [e.strip().lower() for e in target_exchange.split(",") if e.strip()]
        if len(ex_items) > 1:
            exchange_guard = [
                or_(
                    *[
                        models.HubTelemetryReport.exchange_id.ilike(f"%{e}%")
                        for e in ex_items
                    ]
                )
            ]
        elif len(ex_items) == 1:
            exchange_guard = [
                models.HubTelemetryReport.exchange_id.ilike(f"%{ex_items[0]}%")
            ]

    owned_claim_nodes: List[models.HubNode] = []
    if user_node_uuids:
        try:
            owned_claim_res = await db.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid.in_(user_node_uuids)
                )
            )
            owned_claim_nodes = list(owned_claim_res.scalars().all())
        except Exception as e:
            logger.debug(f"promo claim owned nodes lookup failed: {e}")

    owned_by_uuid = {n.node_uuid: n for n in owned_claim_nodes}
    physical_uuids = [n.node_uuid for n in owned_claim_nodes if _is_physical_node(n)]
    central_uuids = [nu for nu in user_node_uuids if nu not in physical_uuids]
    quest_uuids = (
        physical_uuids if payload.quest_type == "node_runner" else central_uuids
    )

    # Node runner structural requirements (owned physical nodes only).
    # Checked BEFORE volume so a user with volume on central hub gets the
    # accurate "not a physical node / too young" message instead of "$0".
    physical_node: Optional[models.HubNode] = None
    for cand in owned_claim_nodes:
        if _is_physical_node(cand):
            if physical_node is None or _datetime_diff_days(
                cand.created_at
            ) > _datetime_diff_days(physical_node.created_at):
                physical_node = cand

    if payload.quest_type == "node_runner":
        if not physical_node:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Physical node requirement not met: you must deploy and run an active physical server node in the network.",
            )

        min_age = int(target_quest.get("min_node_age_days", 14))
        node_age = _datetime_diff_days(physical_node.created_at)
        if node_age < min_age:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Node age requirement not met: physical node active for {node_age} days (minimum {min_age} required).",
            )

    # Wallet requirement for all quests: strictly the user's wallet,
    # with legacy fallback to the explicitly passed node wallet.
    raw_wallet = identity["wallet"] or (
        node.wallet_address if (node and legacy_node_used) else None
    )
    if not raw_wallet or not str(raw_wallet).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A linked and verified EVM wallet address is required to claim quest rewards.",
        )

    wallet_addr_to_check = str(raw_wallet).strip().lower()
    if (
        not re.match(r"^0x[0-9a-f]{40}$", wallet_addr_to_check)
        or wallet_addr_to_check == "0x0000000000000000000000000000000000000000"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or empty EVM wallet address. Please re-bind a valid MetaMask/EVM wallet.",
        )

    # Verify trading volume (strictly broker-verified) in quest context.
    # The central context excludes trades sourced from physical servers so
    # one trade never feeds both quests (mirrors get_promo_status).
    central_source_guard = (
        [
            or_(
                models.HubTelemetryReport.source_node_uuid.is_(None),
                models.HubTelemetryReport.source_node_uuid.not_in(physical_uuids),
            )
        ]
        if payload.quest_type != "node_runner" and physical_uuids
        else []
    )
    verified_volume = 0.0
    if quest_uuids:
        verified_vol_stmt = select(
            func.coalesce(func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0)
        ).where(
            or_(
                models.HubTelemetryReport.node_uuid.in_(quest_uuids),
                models.HubTelemetryReport.source_node_uuid.in_(quest_uuids),
            ),
            *exchange_guard,
            models.HubTelemetryReport.verification_status == "VERIFIED",
            _live_trade_mode_filter(),
            *central_source_guard,
        )
        vol_res = await db.execute(verified_vol_stmt)
        verified_volume = float(vol_res.scalar() or 0.0)

    # In non-node quests, volume consumed by other claimed non-node quests is deducted
    consumed_vol = 0.0
    if payload.quest_type != "node_runner":
        other_non_node_types = [
            q.get("quest_type")
            for q in quests_cfg
            if q.get("quest_type") != "node_runner"
            and q.get("quest_type") != payload.quest_type
        ]
        if other_non_node_types:
            other_claim_filters = []
            for u in user_uids:
                other_claim_filters.append(models.PromoClaim.exchange_uid == str(u))
            if wallet_addr_to_check:
                other_claim_filters.append(
                    func.lower(models.PromoClaim.wallet_address)
                    == func.lower(wallet_addr_to_check)
                )
            if other_claim_filters:
                other_claims_stmt = select(models.PromoClaim.quest_type).where(
                    models.PromoClaim.campaign_id == campaign.id,
                    models.PromoClaim.quest_type.in_(other_non_node_types),
                    or_(*other_claim_filters),
                )
                other_res = await db.execute(other_claims_stmt)
                claimed_other_types = set(other_res.scalars().all())
                consumed_vol = sum(
                    float(q.get("volume_threshold", 0.0))
                    for q in quests_cfg
                    if q.get("quest_type") in claimed_other_types
                )
                verified_volume = max(0.0, verified_volume - consumed_vol)

    if verified_volume < vol_threshold:
        # Check if user has sufficient reported volume that is still pending verification
        total_volume = 0.0
        if quest_uuids:
            total_vol_stmt = select(
                func.coalesce(
                    func.sum(models.HubTelemetryReport.trade_volume_usdt), 0.0
                )
            ).where(
                or_(
                    models.HubTelemetryReport.node_uuid.in_(quest_uuids),
                    models.HubTelemetryReport.source_node_uuid.in_(quest_uuids),
                ),
                *exchange_guard,
                models.HubTelemetryReport.verification_status != "REJECTED",
                _live_trade_mode_filter(),
                *central_source_guard,
            )
            total_vol_res = await db.execute(total_vol_stmt)
            total_volume = float(total_vol_res.scalar() or 0.0)

        if payload.quest_type != "node_runner" and consumed_vol > 0:
            total_volume = max(0.0, total_volume - consumed_vol)

        if total_volume >= vol_threshold:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Trading volume is currently undergoing broker verification: ${verified_volume:,.2f} / ${vol_threshold:,.2f} verified. Please wait for broker confirmation before claiming.",
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Volume requirement not met: ${verified_volume:,.2f} / ${vol_threshold:,.2f} verified on {target_exchange.upper()}.",
            )

    # Reward target: never a чужой requesting node. Quest 1 credits the
    # central owned node (where its volume lives), quest 2 the physical one.
    # The explicitly passed node is used only in the legacy no-identity flow.
    target_node: Optional[models.HubNode] = None
    if payload.quest_type == "node_runner":
        target_node = physical_node
    else:
        for nu in central_uuids:
            if nu in owned_by_uuid:
                target_node = owned_by_uuid[nu]
                break
        if target_node is None:
            target_node = physical_node
    if target_node is None and legacy_node_used:
        target_node = node
    if target_node is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No registered node found for this connection. Please connect or bind your node.",
        )

    if payload.quest_type == "node_runner":
        # Physical presence + age already verified above; here only the
        # activity window on physical nodes remains (trade_window_days from
        # the quest config, default 7). Any non-rejected LIVE trade
        # attributed to OR sourced from a physical node counts (liveness
        # proof); broker verification gates the volume threshold separately
        # with its own message.
        try:
            claim_window_days = max(1, int(target_quest.get("trade_window_days", 7)))
        except (TypeError, ValueError):
            claim_window_days = 7
        window_ago = datetime.now(timezone.utc) - timedelta(days=claim_window_days)

        trade_stmt = (
            select(models.HubTelemetryReport.id)
            .where(
                or_(
                    models.HubTelemetryReport.node_uuid.in_(physical_uuids),
                    models.HubTelemetryReport.source_node_uuid.in_(physical_uuids),
                ),
                *exchange_guard,
                models.HubTelemetryReport.verification_status != "REJECTED",
                _live_trade_mode_filter(),
                models.HubTelemetryReport.created_at >= window_ago,
            )
            .limit(1)
        )
        trade_res = await db.execute(trade_stmt)
        if not trade_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Active trade mining requirement not met: no trades in the last {claim_window_days} days.",
            )

    # Anti-fraud compound check (per quest_type): any of the user's UIDs
    # or wallet already claimed -> 409. Node uuid is intentionally NOT
    # used: one user = many nodes, one claim per (UID, wallet).
    normalized_user_uids = [str(u).strip().lower() for u in user_uids if u]
    anti_fraud_filters = []
    if normalized_user_uids:
        anti_fraud_filters.append(
            func.lower(models.PromoClaim.exchange_uid).in_(normalized_user_uids)
        )
    if wallet_addr_to_check:
        anti_fraud_filters.append(
            func.lower(models.PromoClaim.wallet_address) == wallet_addr_to_check
        )

    claim_check = (
        select(models.PromoClaim)
        .where(
            models.PromoClaim.campaign_id == campaign.id,
            models.PromoClaim.quest_type == payload.quest_type,
            or_(*anti_fraud_filters),
        )
        .limit(1)
    )
    existing_claim = (await db.execute(claim_check)).scalars().first()
    if existing_claim:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Reward already claimed for this account UID, wallet, or node.",
        )

    # Slot availability check
    slot_count_stmt = select(func.count(models.PromoClaim.id)).where(
        models.PromoClaim.campaign_id == campaign.id,
        models.PromoClaim.quest_type == payload.quest_type,
    )
    total_claimed = int((await db.execute(slot_count_stmt)).scalar() or 0)
    total_slots = int(target_quest.get("total_slots", 1000))
    if total_claimed >= total_slots:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="All available slots for this quest have already been claimed.",
        )

    # Atomic allocation of pool tokens
    from sqlalchemy import update

    atomic_stmt = (
        update(models.PromoCampaign)
        .where(
            models.PromoCampaign.id == campaign.id,
            models.PromoCampaign.distributed + reward
            <= models.PromoCampaign.total_pool,
        )
        .values(distributed=models.PromoCampaign.distributed + reward)
    )
    update_res = await db.execute(atomic_stmt)
    if update_res.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Campaign reward pool exhausted.",
        )

    reward_type = target_quest.get("reward_type", "token")
    nft_token_id = target_quest.get("nft_token_id")
    nft_name = target_quest.get("nft_name") or f"Genesis Pass #{nft_token_id or 1}"
    claim_status = "reserved" if reward_type == "nft" else "credited"

    # Create PromoClaim record (bound to master UID + wallet, credited
    # to the user's primary node so the card aggregate shows it).
    claim_record = models.PromoClaim(
        campaign_id=campaign.id,
        quest_type=payload.quest_type,
        node_uuid=target_node.node_uuid,
        exchange_uid=master_uid,
        wallet_address=wallet_addr_to_check,
        reward_amount=reward,
        verified_volume=verified_volume,
        status=claim_status,
    )
    db.add(claim_record)

    if reward_type == "nft":
        success_msg = f"NFT Pass #{nft_token_id or 1} ({nft_name}) successfully reserved! Your wallet {wallet_addr_to_check} has been registered for the Thirdweb Airdrop on Arbitrum One."
    else:
        # Credit HubNode total_mined & MiningLedger only for token rewards
        await db.execute(
            update(models.HubNode)
            .where(models.HubNode.node_uuid == target_node.node_uuid)
            .values(total_mined=func.coalesce(models.HubNode.total_mined, 0.0) + reward)
        )
        today = datetime.now(timezone.utc).date()
        ledger_stmt = select(models.MiningLedger).where(
            models.MiningLedger.node_uuid == target_node.node_uuid,
            models.MiningLedger.epoch_date == today,
        )
        ledger_entry = (await db.execute(ledger_stmt)).scalars().first()
        if ledger_entry:
            ledger_entry.total_reward = float(ledger_entry.total_reward or 0.0) + reward
            ledger_entry.welcome_bonus = (
                float(ledger_entry.welcome_bonus or 0.0) + reward
            )
        else:
            new_ledger = models.MiningLedger(
                node_uuid=target_node.node_uuid,
                epoch_date=today,
                total_reward=reward,
                welcome_bonus=reward,
                base_reward=0.0,
                referral_bonus=0.0,
            )
            db.add(new_ledger)
        success_msg = f"Successfully claimed {reward:,.0f} $DEPTH!"

    try:
        await db.commit()
    except IntegrityError as err:
        await db.rollback()
        logger.warning(
            f"[PROMO_CLAIM] Concurrent/duplicate claim prevented by database constraint: {err}"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Reward already claimed for this account UID, wallet, or node.",
        )

    return schemas.PromoClaimResponse(
        success=True,
        message=success_msg,
        reward_amount=reward,
        quest_type=payload.quest_type,
        claimed_at=datetime.now(timezone.utc),
        reward_type=reward_type,
        nft_token_id=nft_token_id,
    )


@router.get(
    "/promo/admin/campaigns",
    response_model=List[schemas.PromoCampaignAdminResponse],
)
async def list_promo_campaigns_admin(
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: list all promo campaigns.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Promo campaigns can only be managed on the Central Federation Hub.",
        )
    await _verify_admin_access_async(authorization, db)
    stmt = select(models.PromoCampaign).order_by(models.PromoCampaign.created_at.desc())
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post(
    "/promo/admin/campaigns",
    response_model=schemas.PromoCampaignAdminResponse,
)
async def create_or_update_promo_campaign_admin(
    payload: schemas.PromoCampaignCreateOrUpdate,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: create or update a promo campaign configuration.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Promo campaigns can only be managed on the Central Federation Hub.",
        )
    await _verify_admin_access_async(authorization, db)

    # Guard against accidental campaign wipes: an upsert with an empty quest
    # list would silently delete every quest card for all users (and the
    # status endpoint would return zero quests). Such payloads are rejected.
    if not payload.quests:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Campaign must contain at least one quest. Refusing to wipe all quests.",
        )

    stmt = select(models.PromoCampaign).where(models.PromoCampaign.id == payload.id)
    res = await db.execute(stmt)
    campaign = res.scalars().first()

    if campaign:
        campaign.name = payload.name
        campaign.description = payload.description
        campaign.exchange_id = payload.exchange_id
        campaign.total_pool = payload.total_pool
        campaign.admin_only = payload.admin_only
        campaign.is_active = payload.is_active
        campaign.quests = payload.quests
        campaign.ui_config = payload.ui_config
    else:
        campaign = models.PromoCampaign(
            id=payload.id,
            name=payload.name,
            description=payload.description,
            exchange_id=payload.exchange_id,
            total_pool=payload.total_pool,
            distributed=0.0,
            admin_only=payload.admin_only,
            is_active=payload.is_active,
            quests=payload.quests,
            ui_config=payload.ui_config,
        )
        db.add(campaign)

    await db.commit()
    await db.refresh(campaign)
    return campaign


@router.delete(
    "/promo/admin/campaigns/{campaign_id}",
    response_model=schemas.PromoCampaignDeleteResponse,
)
async def delete_promo_campaign_admin(
    campaign_id: str,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: delete a promo campaign and its associated claims.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Promo campaigns can only be managed on the Central Federation Hub.",
        )
    await _verify_admin_access_async(authorization, db)

    stmt = select(models.PromoCampaign).where(models.PromoCampaign.id == campaign_id)
    res = await db.execute(stmt)
    campaign = res.scalars().first()

    if not campaign:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Campaign '{campaign_id}' not found.",
        )

    from sqlalchemy import delete

    # Delete any claims associated with this campaign first (FK integrity)
    delete_claims_stmt = delete(models.PromoClaim).where(
        models.PromoClaim.campaign_id == campaign_id
    )
    await db.execute(delete_claims_stmt)

    await db.delete(campaign)
    await db.commit()

    return schemas.PromoCampaignDeleteResponse(
        success=True,
        message=f"Campaign '{campaign_id}' deleted successfully.",
    )


@router.get("/promo/admin/claims/export")
async def export_promo_claims_admin(
    campaign_id: Optional[str] = None,
    quest_type: Optional[str] = None,
    format: str = "thirdweb",
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: export claimed promo wallets in Thirdweb CSV format.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Promo claims can only be exported on the Central Federation Hub.",
        )
    auth_header = authorization or (f"Bearer {token}" if token else None)
    await _verify_admin_access_async(auth_header, db)

    clean_campaign_id = campaign_id.strip() if campaign_id else None

    # Base preset mapping (token0 -> 0, token1 -> 1, token2 -> 2)
    quest_token_map: dict[str, int] = {
        "telemetry_pass": 0,
        "api_volume": 1,
        "api_pioneer": 1,
        "node_runner": 2,
    }

    if clean_campaign_id:
        camp_stmt = select(models.PromoCampaign).where(
            models.PromoCampaign.id == clean_campaign_id
        )
        camp_res = await db.execute(camp_stmt)
        campaign = camp_res.scalars().first()
        if campaign and campaign.quests:
            for q in campaign.quests:
                qt = q.get("quest_type")
                tid = q.get("nft_token_id")
                if tid is not None:
                    try:
                        quest_token_map[qt] = int(tid)
                    except (ValueError, TypeError):
                        pass

    stmt = select(models.PromoClaim).where(
        models.PromoClaim.status != "rejected",
    )
    if clean_campaign_id:
        stmt = stmt.where(models.PromoClaim.campaign_id == clean_campaign_id)
    if quest_type:
        stmt = stmt.where(models.PromoClaim.quest_type == quest_type)
    stmt = stmt.order_by(models.PromoClaim.claimed_at.asc())
    claims_res = await db.execute(stmt)
    claims = claims_res.scalars().all()

    import io
    import csv

    output = io.StringIO()
    writer = csv.writer(output)

    # Thirdweb Edition Drop Airdrop CSV: address,tokenId,quantity
    writer.writerow(["address", "tokenId", "quantity"])
    for c in claims:
        default_tid = (
            0
            if c.quest_type == "telemetry_pass"
            else (2 if c.quest_type == "node_runner" else 1)
        )
        token_id = quest_token_map.get(c.quest_type, default_tid)
        writer.writerow([c.wallet_address, token_id, 1])

    csv_data = output.getvalue()
    filename_camp = clean_campaign_id or "all"
    filename = f"thirdweb_airdrop_{filename_camp}_{quest_type or 'all'}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/promo/admin/claims")
async def list_promo_claims_admin(
    campaign_id: Optional[str] = None,
    quest_type: Optional[str] = None,
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: list all claims for a campaign.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Promo claims can only be viewed on the Central Federation Hub.",
        )
    auth_header = authorization or (f"Bearer {token}" if token else None)
    await _verify_admin_access_async(auth_header, db)

    stmt = select(models.PromoClaim).where(
        models.PromoClaim.status != "rejected",
    )
    if campaign_id and campaign_id.strip():
        stmt = stmt.where(models.PromoClaim.campaign_id == campaign_id.strip())
    if quest_type:
        stmt = stmt.where(models.PromoClaim.quest_type == quest_type)
    stmt = stmt.order_by(models.PromoClaim.claimed_at.desc())
    claims_res = await db.execute(stmt)
    claims = claims_res.scalars().all()

    return [
        {
            "id": c.id,
            "campaign_id": c.campaign_id,
            "quest_type": c.quest_type,
            "wallet_address": c.wallet_address,
            "exchange_uid": c.exchange_uid,
            "reward_amount": c.reward_amount,
            "verified_volume": c.verified_volume,
            "status": c.status,
            "claimed_at": c.claimed_at.isoformat() if c.claimed_at else None,
        }
        for c in claims
    ]


@router.post(
    "/promo/admin/relink-node",
    response_model=schemas.PromoNodeRelinkResponse,
)
async def relink_promo_node_admin(
    payload: schemas.PromoNodeRelinkRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: (re)bind a HubNode to a referrer, overriding the one-time rule.

    Needed when the referral was attached retroactively (heartbeat pings only
    carry the code for their own physical identity, never for the volume
    wallet node) or was bound to the wrong referrer. Every override is
    audit-logged. Past finalized epochs are NOT rewritten; the live estimate
    and future epochs pick the new link up immediately.

    Strictly restricted to Central Federation Hub (IS_CENTRAL_HUB=true).
    """
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Node referral links can only be managed on the Central Federation Hub.",
        )
    await _verify_admin_access_async(authorization, db)

    admin_label = "hub_admin_key"
    if authorization and authorization.startswith("Bearer "):
        try:
            from .auth import get_current_user_from_token

            admin_user = await get_current_user_from_token(
                authorization.split(" ")[1], db
            )
            if admin_user:
                admin_label = getattr(admin_user, "username", None) or str(
                    getattr(admin_user, "id", "admin")
                )
        except Exception:
            pass

    node_stmt = select(models.HubNode).where(
        models.HubNode.node_uuid == payload.node_uuid
    )
    node = (await db.execute(node_stmt)).scalars().first()
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Node '{payload.node_uuid}' not found.",
        )

    target_uuid = await _resolve_referrer_node(db, payload.referrer_code)
    if not target_uuid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Referrer code '{payload.referrer_code}' does not resolve to "
                "any node or user. The link was not changed."
            ),
        )
    if target_uuid == node.node_uuid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A node cannot refer itself.",
        )
    if await crud.referrer_link_creates_cycle(db, node.node_uuid, target_uuid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Referral cycle detected: this link would close a referral ring.",
        )

    previous = node.referrer_node_uuid
    if previous == target_uuid:
        return schemas.PromoNodeRelinkResponse(
            success=True,
            message="Node is already linked to this referrer. No changes made.",
            node_uuid=node.node_uuid,
            referrer_node_uuid=target_uuid,
            previous_referrer_node_uuid=previous,
        )

    node.referrer_node_uuid = target_uuid
    await db.commit()

    try:
        audit_logger.log_event(
            event_type=AuditEventType.NODE_REFERRER_RELINKED,
            username=admin_label,
            ip_address=audit_client_ip(request),
            success=True,
            details={
                "node_uuid": node.node_uuid,
                "referrer_code": payload.referrer_code,
                "previous_referrer_node_uuid": previous,
                "new_referrer_node_uuid": target_uuid,
            },
            severity="WARNING",
        )
    except Exception as audit_err:
        logger.debug(f"Failed to write relink audit entry: {audit_err}")

    return schemas.PromoNodeRelinkResponse(
        success=True,
        message=(
            "Node referral link updated. Live estimates and future epochs "
            "use the new link immediately; past finalized epochs are unchanged."
            if previous
            else "Node linked to referrer. Live estimates and future epochs "
            "use the new link immediately."
        ),
        node_uuid=node.node_uuid,
        referrer_node_uuid=target_uuid,
        previous_referrer_node_uuid=previous,
    )
