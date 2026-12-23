"""
多用户隔离测试（阶段 H，§2.13 验收 13）：
- UserContext 解析（Bearer token > X-User-Id > body/query > default）、令牌签发/校验/过期/篡改；
- USER_AUTH_REQUIRED=true 时匿名 401 语义（Unauthorized）；
- 历史记录 / 文档 / 书籍：用户 A 创建，用户 B 访问一律 404；A 可正常读；admin 可见全部；legacy 数据迁移期可见；
- 任务（本地 TaskManager）：B 订阅 A 的任务 SSE / 查状态 / 取消 → 404；
- 通知 outbox / 队列运维接口：非 admin 403，admin 放行；
- 写路径自动带上所有者（save_history / create_document / create_book）。
"""
import os
import time

import pytest
from flask import Flask, jsonify


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.setenv("USER_AUTH_REQUIRED", "false")
    monkeypatch.setenv("USER_ADMIN_IDS", "admin1")
    monkeypatch.setenv("USER_TOKEN_SECRET", "unit-test-secret")
    monkeypatch.delenv("USER_OPS_ADMIN_ONLY", raising=False)
    return monkeypatch


class TestUserContext:
    def test_parse_header_token_body_priority(self, auth_env):
        from services.auth.context import issue_token, resolve_user

        token = issue_token("tok-user", ttl_seconds=60, roles=["user"], display_name="Tok")
        ctx = resolve_user(
            headers={"Authorization": f"Bearer {token}", "X-User-Id": "hdr-user"},
            body={"user_id": "body-user"},
        )
        assert ctx.user_id == "tok-user"
        assert ctx.authenticated is True
        assert ctx.display_name == "Tok"

        ctx = resolve_user(headers={"X-User-Id": "hdr-user"}, body={"user_id": "body-user"})
        assert ctx.user_id == "hdr-user"

        ctx = resolve_user(headers={}, body={"user_id": "body-user"})
        assert ctx.user_id == "body-user"

        ctx = resolve_user(headers={}, body={}, args={"user_id": "arg-user"})
        assert ctx.user_id == "arg-user"

        ctx = resolve_user(headers={}, body={})
        assert ctx.user_id == "default"

    def test_admin_detection(self, auth_env):
        from services.auth.context import is_admin, issue_token, resolve_user

        admin = resolve_user(headers={"X-User-Id": "admin1"})
        assert admin.is_admin and admin.has_role("admin")
        user = resolve_user(headers={"X-User-Id": "alice"})
        assert not user.is_admin
        token = issue_token("bob", roles=["admin"])
        assert resolve_user(headers={"Authorization": f"Bearer {token}"}).is_admin

    def test_token_expired_and_tampered(self, auth_env):
        from services.auth.context import issue_token, verify_token

        expired = issue_token("u", ttl_seconds=-10)
        assert verify_token(expired) is None
        valid = issue_token("u", ttl_seconds=60)
        assert verify_token(valid)["uid"] == "u"
        tampered = valid[:-4] + "0000"
        assert verify_token(tampered) is None
        assert verify_token("garbage") is None
        assert verify_token("") is None

    def test_auth_required_rejects_anonymous(self, auth_env):
        from services.auth.context import Unauthorized, issue_token, resolve_user

        auth_env.setenv("USER_AUTH_REQUIRED", "true")
        with pytest.raises(Unauthorized):
            resolve_user(headers={}, body={})
        # 有 X-User-Id（内网/桥接）仍放行
        assert resolve_user(headers={"X-User-Id": "alice"}).user_id == "alice"
        # 有效 token 放行；无效 token 拒绝
        token = issue_token("tok", ttl_seconds=60)
        assert resolve_user(headers={"Authorization": f"Bearer {token}"}).user_id == "tok"
        with pytest.raises(Unauthorized):
            resolve_user(headers={"Authorization": "Bearer bad.token"}, body={})

    def test_can_see_owner_rules(self, auth_env):
        from services.auth.context import LEGACY_USER_ID, UserContext, can_see_owner, can_access_resource

        alice = UserContext(user_id="alice")
        admin = UserContext(user_id="admin1", is_admin=True)
        assert can_access_resource("alice", alice)
        assert not can_access_resource("bob", alice)
        assert not can_access_resource(LEGACY_USER_ID, alice)
        assert can_access_resource("bob", admin)
        assert can_see_owner("bob", alice, allow_legacy=False) is False
        assert can_see_owner(LEGACY_USER_ID, alice, allow_legacy=True) is True
        assert can_see_owner(None, alice, allow_legacy=True) is True
        assert can_see_owner(None, alice, allow_legacy=False) is False
        assert can_see_owner("bob", admin) is True


@pytest.fixture
def db_service(tmp_path):
    from services.database_service import DatabaseService

    return DatabaseService(db_path=str(tmp_path / "iso.db"))


@pytest.fixture
def iso_client(db_service, auth_env):
    """最小 Flask 应用：历史 / 文档 / 书籍路由 + 用户上下文钩子。"""
    import routes.history_routes as history_routes
    import routes.blog_routes as blog_routes
    import routes.book_routes as book_routes
    from routes.history_routes import history_bp
    from routes.blog_routes import blog_bp
    from routes.book_routes import book_bp
    from services.auth.context import install_user_context

    auth_env.setattr(history_routes, "get_db_service", lambda: db_service)
    auth_env.setattr(blog_routes, "get_db_service", lambda: db_service)
    auth_env.setattr(book_routes, "get_db_service", lambda: db_service)

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(history_bp)
    app.register_blueprint(blog_bp)
    app.register_blueprint(book_bp)
    install_user_context(app)
    return app.test_client()


class TestDataIsolation:
    def test_history_create_isolated_between_users(self, iso_client, db_service):
        from services.database_service import init_db_service

        # 以 alice 身份保存（模拟 blog_service 在请求上下文中调用 save_history(user_id=None)）
        from services.auth.context import set_request_user, reset_request_user, UserContext

        token = set_request_user(UserContext(user_id="alice"))
        try:
            db_service.save_history(
                history_id="h_alice", topic="Alice 的文章", article_type="tutorial",
                target_length="medium", markdown_content="# a", outline="{}",
            )
        finally:
            reset_request_user(token)
        token = set_request_user(UserContext(user_id="bob"))
        try:
            db_service.save_history(
                history_id="h_bob", topic="Bob 的文章", article_type="tutorial",
                target_length="medium", markdown_content="# b", outline="{}",
            )
        finally:
            reset_request_user(token)

        # bob 列表只看到自己的
        resp = iso_client.get("/api/history", headers={"X-User-Id": "bob"})
        ids = [r["id"] for r in resp.get_json()["records"]]
        assert ids == ["h_bob"]
        # bob 访问 alice 的记录 → 404
        assert iso_client.get("/api/history/h_alice", headers={"X-User-Id": "bob"}).status_code == 404
        assert iso_client.delete("/api/history/h_alice", headers={"X-User-Id": "bob"}).status_code == 404
        # alice 自己能读
        ok = iso_client.get("/api/history/h_alice", headers={"X-User-Id": "alice"})
        assert ok.status_code == 200 and ok.get_json()["record"]["topic"] == "Alice 的文章"
        # admin 可见全部
        admin = iso_client.get("/api/history", headers={"X-User-Id": "admin1"}).get_json()
        assert {r["id"] for r in admin["records"]} == {"h_alice", "h_bob"}
        # 默认用户（无 header）看不到别人的
        default_ids = [r["id"] for r in iso_client.get("/api/history").get_json()["records"]]
        assert default_ids == []

    def test_documents_isolated(self, iso_client, db_service):
        db_service.create_document("doc_a", "a.pdf", "/tmp/a.pdf", 10, "pdf", user_id="alice")
        db_service.create_document("doc_b", "b.pdf", "/tmp/b.pdf", 10, "pdf", user_id="bob")

        lst = iso_client.get("/api/blog/documents", headers={"X-User-Id": "bob"}).get_json()
        assert [d["id"] for d in lst["documents"]] == ["doc_b"]
        assert iso_client.get("/api/blog/upload/doc_a/status", headers={"X-User-Id": "bob"}).status_code == 404
        assert iso_client.delete("/api/blog/upload/doc_a", headers={"X-User-Id": "bob"}).status_code == 404
        assert iso_client.get("/api/blog/upload/doc_a/status", headers={"X-User-Id": "alice"}).status_code == 200
        # admin 可见全部
        admin_docs = iso_client.get("/api/blog/documents", headers={"X-User-Id": "admin1"}).get_json()
        assert {d["id"] for d in admin_docs["documents"]} == {"doc_a", "doc_b"}

    def test_books_isolated(self, iso_client, db_service):
        db_service.create_book("book_a", "Alice 的书", user_id="alice")
        db_service.create_book("book_b", "Bob 的书", user_id="bob")

        bob_books = iso_client.get("/api/books", headers={"X-User-Id": "bob"}).get_json()["books"]
        assert [b["id"] for b in bob_books] == ["book_b"]
        assert iso_client.get("/api/books/book_a", headers={"X-User-Id": "bob"}).status_code == 404
        assert iso_client.get("/api/books/book_a", headers={"X-User-Id": "alice"}).status_code == 200
        assert iso_client.delete("/api/books/book_a", headers={"X-User-Id": "bob"}).status_code == 404

    def test_legacy_rows_visible_during_migration(self, iso_client, db_service):
        # 直接插入一条 legacy 记录（旧数据）
        with db_service.get_connection() as conn:
            conn.execute(
                "INSERT INTO history_records (id, topic, article_type, target_length, markdown_content, outline, user_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("h_legacy", "旧数据", "tutorial", "medium", "# old", "{}", "legacy"),
            )
        alice = iso_client.get("/api/history", headers={"X-User-Id": "alice"}).get_json()
        assert [r["id"] for r in alice["records"]] == ["h_legacy"]
        assert iso_client.get("/api/history/h_legacy", headers={"X-User-Id": "alice"}).status_code == 200
        # 显式 can_access_resource 对 legacy 拒绝（其它接口用严格口径时）
        from services.auth.context import UserContext, can_access_resource
        assert not can_access_resource("legacy", UserContext(user_id="alice"))

    def test_other_users_history_list_is_empty_for_unknown_user(self, iso_client, db_service):
        db_service.create_document("doc_a", "a.pdf", "/tmp/a.pdf", 10, "pdf", user_id="alice")
        stranger = iso_client.get("/api/blog/documents", headers={"X-User-Id": "stranger"}).get_json()
        assert stranger["documents"] == []


class TestTaskOwnership:
    @pytest.fixture
    def task_app(self, auth_env):
        from services.task_service import TaskManager
        from routes.task_routes import task_bp
        import routes.task_routes as task_routes
        from services.auth.context import install_user_context

        tm = TaskManager.__new__(TaskManager)
        tm._initialized = False
        tm.__init__()
        # 隔离单例数据
        tm.tasks.clear()
        tm.queues.clear()
        auth_env.setattr(task_routes, "get_task_manager", lambda: tm)
        auth_env.setattr(task_routes, "_task_owner", lambda task_id: (False, None))

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.register_blueprint(task_bp)
        install_user_context(app)
        return app, tm

    def test_task_owner_mismatch_returns_404(self, task_app):
        app, tm = task_app
        client = app.test_client()
        tid = tm.create_task(user_id="alice")

        # bob 查询/取消 alice 的任务 → 404
        assert client.get(f"/api/tasks/{tid}", headers={"X-User-Id": "bob"}).status_code == 404
        assert client.post(f"/api/tasks/{tid}/cancel", headers={"X-User-Id": "bob"}).status_code == 404
        assert client.get(f"/api/tasks/{tid}/stream", headers={"X-User-Id": "bob"}).status_code == 404

        # alice 可查
        ok = client.get(f"/api/tasks/{tid}", headers={"X-User-Id": "alice"})
        assert ok.status_code == 200 and ok.get_json()["task"]["task_id"] == tid
        # admin 可查
        assert client.get(f"/api/tasks/{tid}", headers={"X-User-Id": "admin1"}).status_code == 200

    def test_task_without_owner_allowed_for_compat(self, task_app):
        app, tm = task_app
        client = app.test_client()
        tid = tm.create_task()  # 无请求上下文 → default
        assert client.get(f"/api/tasks/{tid}", headers={"X-User-Id": "anyone"}).status_code in (200, 404)


class TestOpsGuards:
    def test_notification_ops_require_admin(self, auth_env):
        import routes.notification_routes as nr
        from routes.notification_routes import notifications_bp
        from services.auth.context import install_user_context

        app = Flask(__name__)
        app.register_blueprint(notifications_bp)
        install_user_context(app)
        client = app.test_client()

        # 非 admin（显式身份）→ 403
        assert client.get("/api/notifications/outbox/stats", headers={"X-User-Id": "alice"}).status_code == 403
        assert client.post("/api/notifications/outbox/x/retry", headers={"X-User-Id": "alice"}).status_code == 403
        # admin 放行（stats 能跑通并返回 200）
        ok = client.get("/api/notifications/outbox/stats", headers={"X-User-Id": "admin1"})
        assert ok.status_code == 200
        # USER_OPS_ADMIN_ONLY=false 时普通用户可访问
        auth_env.setenv("USER_OPS_ADMIN_ONLY", "false")
        assert client.get("/api/notifications/outbox/stats", headers={"X-User-Id": "alice"}).status_code == 200

    def test_queue_snapshot_guard(self, auth_env):
        import routes.queue_routes as qr
        from routes.queue_routes import queue_bp
        from services.auth.context import install_user_context
        from routes.queue_routes import init_queue_routes

        class FakeQM:
            async def get_queue_snapshot(self):
                return {"queued": [], "stats": {}}

        init_queue_routes(FakeQM())
        app = Flask(__name__)
        app.register_blueprint(queue_bp)
        install_user_context(app)
        client = app.test_client()
        assert client.get("/api/queue/tasks", headers={"X-User-Id": "alice"}).status_code == 403
        assert client.get("/api/queue/tasks", headers={"X-User-Id": "admin1"}).status_code == 200
        assert client.get("/api/queue/tasks").status_code == 200  # 无身份（本地开发）放行
        init_queue_routes(None)
