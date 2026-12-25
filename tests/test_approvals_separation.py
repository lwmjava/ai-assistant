"""审批职责分离：发起人不能自批，管理员决定，执行与取消仍属发起人。"""

from collections.abc import Iterator

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.agents.tools.base import Tool, ToolRegistry
from app.agents.tools.contract import RiskLevel, ToolContract, ToolPermission
from app.core import log_context
from app.core.security import Role
from app.models.approval import ActionApproval
from app.models.user import Tenant, User
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    clear_approval_context,
    execute_approval,
    get_approval,
    list_approvals,
    open_pending,
    reject_approval,
)


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Tenant(id="tenant-a", name="A"))
        db.add(Tenant(id="tenant-b", name="B"))
        db.add(User(
            id="requester", tenant_id="tenant-a", username="requester",
            hashed_password="", role=Role.MEMBER.value,
        ))
        db.add(User(
            id="admin-a", tenant_id="tenant-a", username="admin-a",
            hashed_password="", role=Role.TENANT_ADMIN.value,
        ))
        db.add(User(
            id="admin-a2", tenant_id="tenant-a", username="admin-a2",
            hashed_password="", role=Role.TENANT_ADMIN.value,
        ))
        db.add(User(
            id="sysadmin", tenant_id="tenant-a", username="sysadmin",
            hashed_password="", role=Role.SYSTEM_ADMIN.value,
        ))
        db.add(User(
            id="admin-b", tenant_id="tenant-b", username="admin-b",
            hashed_password="", role=Role.TENANT_ADMIN.value,
        ))
        db.add(User(
            id="member-a", tenant_id="tenant-a", username="member-a",
            hashed_password="", role=Role.MEMBER.value,
        ))
        db.add(User(
            id="admin-requester", tenant_id="tenant-a", username="admin-requester",
            hashed_password="", role=Role.TENANT_ADMIN.value,
        ))
        db.commit()
        yield db
    clear_approval_context()
    log_context.clear()


def _user(session: Session, user_id: str) -> User:
    user = session.get(User, user_id)
    assert user is not None
    return user


def _pending(session: Session, requester_id: str = "requester") -> ActionApproval:
    return open_pending(
        session, _user(session, requester_id),
        resource="tools", action="note", risk="L2", arguments={"path": "a.txt"},
    )


def _registry() -> ToolRegistry:
    async def _run(arguments: dict) -> str:
        return "done"

    tool = Tool(
        name="note",
        description="记录一次调用",
        parameters={"type": "object", "additionalProperties": True},
        func=_run,
        contract=ToolContract(
            version="1.0.0",
            permission=ToolPermission(authenticated=True, tenant_scoped=True),
            risk=RiskLevel.L2,
            side_effect="write",
            timeout_seconds=5.0,
        ),
    )
    registry = ToolRegistry()
    registry._tools[tool.name] = tool
    return registry


def test_requester_cannot_approve_or_reject_own(session: Session) -> None:
    row = _pending(session)
    requester = _user(session, "requester")
    with pytest.raises(ApprovalError) as approve_err:
        approve_approval(session, requester, row.id)
    assert approve_err.value.status_code == 403
    with pytest.raises(ApprovalError) as reject_err:
        reject_approval(session, requester, row.id)
    assert reject_err.value.status_code == 403
    assert session.get(ActionApproval, row.id).status == "pending"


def test_admin_requester_needs_another_admin(session: Session) -> None:
    row = _pending(session, "admin-requester")
    with pytest.raises(ApprovalError) as self_err:
        approve_approval(session, _user(session, "admin-requester"), row.id)
    assert self_err.value.status_code == 403
    view = approve_approval(session, _user(session, "admin-a"), row.id)
    assert view.status == "approved"
    assert view.approver_id == "admin-a"


def test_tenant_admin_approves_and_records_approver(session: Session) -> None:
    row = _pending(session)
    view = approve_approval(session, _user(session, "admin-a"), row.id)
    assert view.status == "approved"
    assert view.approver_id == "admin-a"
    assert view.requester_id == "requester"
    stored = session.get(ActionApproval, row.id)
    assert stored.approver_id == "admin-a"


def test_non_admin_member_cannot_see_or_decide_others(session: Session) -> None:
    row = _pending(session)
    member = _user(session, "member-a")
    with pytest.raises(ApprovalError) as visible_err:
        get_approval(session, member, row.id)
    assert visible_err.value.status_code == 404
    with pytest.raises(ApprovalError) as approve_err:
        approve_approval(session, member, row.id)
    assert approve_err.value.status_code == 404
    assert row.id not in {item.id for item in list_approvals(session, member)}


def test_tenant_admin_cannot_cross_tenant(session: Session) -> None:
    row = _pending(session)
    with pytest.raises(ApprovalError) as err:
        approve_approval(session, _user(session, "admin-b"), row.id)
    assert err.value.status_code == 404
    assert row.id not in {item.id for item in list_approvals(session, _user(session, "admin-b"))}


def test_system_admin_cross_tenant_and_lists(session: Session) -> None:
    row = _pending(session)
    view = approve_approval(session, _user(session, "sysadmin"), row.id)
    assert view.status == "approved"
    assert row.id in {item.id for item in list_approvals(session, _user(session, "sysadmin"))}
    tenant_list = list_approvals(session, _user(session, "admin-a"))
    assert row.id in {item.id for item in tenant_list}


@pytest.mark.asyncio
async def test_execute_and_cancel_stay_with_requester(session: Session) -> None:
    row = _pending(session)
    approve_approval(session, _user(session, "admin-a"), row.id)
    admin = _user(session, "admin-a")
    with pytest.raises(ApprovalError) as exec_err:
        await execute_approval(session, admin, row.id, _registry())
    assert exec_err.value.status_code == 404
    with pytest.raises(ApprovalError) as cancel_err:
        cancel_approval(session, admin, row.id)
    assert cancel_err.value.status_code == 404
    requester = _user(session, "requester")
    view = await execute_approval(session, requester, row.id, _registry())
    assert view.execution_count == 1


@pytest.mark.asyncio
async def test_revocation_binds_requester_not_approver(session: Session) -> None:
    row = _pending(session)
    approve_approval(session, _user(session, "admin-a"), row.id)
    requester = _user(session, "requester")
    requester.token_version += 1
    session.add(requester)
    session.commit()
    with pytest.raises(ApprovalError):
        await execute_approval(session, requester, row.id, _registry())
    assert session.get(ActionApproval, row.id).status == "revoked"


def test_requester_still_sees_own_and_can_cancel(session: Session) -> None:
    row = _pending(session)
    requester = _user(session, "requester")
    assert get_approval(session, requester, row.id).id == row.id
    assert row.id in {item.id for item in list_approvals(session, requester)}
    view = cancel_approval(session, requester, row.id)
    assert view.status == "cancelled"
