import os
import sqlite3
import time
from pathlib import Path

import admin_auth
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse


ADMIN_HTML = Path(__file__).resolve().parent / "static" / "admin.html"


class _DatabaseProxy:
    def __init__(self, resolve_database):
        self._resolve_database = resolve_database

    def __getattr__(self, name):
        return getattr(self._resolve_database(), name)


def create_admin_router(database, apply_order_status, deliver_order_notification, login_attempts, verify_session_token):
    database = _DatabaseProxy(database)
    router = APIRouter()

    def require_admin(request: Request):
        token = request.cookies.get("ishmart_admin")
        if not verify_session_token(token):
            raise HTTPException(status_code=401, detail="Admin login required")

    @router.get("/admin")
    async def admin_dashboard():
        return FileResponse(ADMIN_HTML)

    @router.get("/api/admin/session")
    async def admin_session(request: Request):
        return {
            "authenticated": verify_session_token(request.cookies.get("ishmart_admin")),
            "configured": admin_auth.config_ready(),
        }

    @router.get("/api/business-settings")
    async def business_settings_api(request: Request):
        require_admin(request)
        return {"service_areas": database.get_business_setting("service_areas", ["Dharan"])}

    @router.put("/api/business-settings")
    async def update_business_settings_api(request: Request):
        require_admin(request)
        payload = await request.json()
        areas = payload.get("service_areas")
        if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
            raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
        areas = list(dict.fromkeys(area.strip() for area in areas))
        if len(areas) > 20 or any(len(area) > 80 for area in areas):
            raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
        database.set_business_setting("service_areas", areas)
        return {"service_areas": areas}

    @router.post("/api/admin/login")
    async def admin_login(request: Request, response: Response):
        if not admin_auth.config_ready():
            raise HTTPException(status_code=503, detail="Set ADMIN_PASSWORD_HASH and ADMIN_SESSION_SECRET in .env")
        client_ip = request.client.host if request.client else "unknown"
        now = time.time()
        attempts = [stamp for stamp in login_attempts.get(client_ip, []) if now - stamp < 900]
        if len(attempts) >= 10:
            raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
        payload = await request.json()
        if not admin_auth.verify_password(str(payload.get("password", ""))):
            attempts.append(now)
            login_attempts[client_ip] = attempts
            raise HTTPException(status_code=401, detail="Incorrect password")
        login_attempts.pop(client_ip, None)
        response.set_cookie(
            "ishmart_admin", admin_auth.create_session_token(), max_age=admin_auth.SESSION_MAX_AGE,
            httponly=True, secure=os.getenv("ADMIN_COOKIE_SECURE", "false").lower() == "true",
            samesite="strict", path="/",
        )
        return {"authenticated": True}

    @router.post("/api/admin/logout")
    async def admin_logout(response: Response):
        response.delete_cookie("ishmart_admin", path="/", httponly=True, samesite="strict")
        return {"authenticated": False}

    @router.get("/api/dashboard")
    async def dashboard_stats(request: Request):
        require_admin(request)
        return database.dashboard(request.query_params.get("from"), request.query_params.get("to"))

    @router.get("/api/orders")
    async def orders_api(request: Request):
        require_admin(request)
        return database.list_orders(
            query=request.query_params.get("q"), status=request.query_params.get("status"),
            date_from=request.query_params.get("from"), date_to=request.query_params.get("to"),
        )

    @router.get("/api/orders/{order_id}")
    async def order_detail_api(order_id: str, request: Request):
        require_admin(request)
        order = database.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        with database.connection() as connection:
            order["status_history"] = [dict(row) for row in connection.execute(
                "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
                (order["id"],),
            )]
        return order

    @router.patch("/api/orders/{order_id}")
    async def update_order_api(order_id: str, request: Request):
        require_admin(request)
        payload = await request.json()
        status = str(payload.get("status", ""))
        rejection_reason = str(payload.get("rejection_reason", ""))
        if status == "rejected" and not rejection_reason.strip():
            raise HTTPException(status_code=400, detail="A rejection reason is required")
        return await apply_order_status(order_id, status, rejection_reason, "admin")

    @router.get("/api/customers")
    async def customers_api(request: Request):
        require_admin(request)
        return database.list_customers(request.query_params.get("q"))

    @router.get("/api/customers/{customer_id}")
    async def customer_detail_api(customer_id: int, request: Request):
        require_admin(request)
        customer = database.customer_detail(customer_id)
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")
        return customer

    @router.get("/api/products")
    async def products_api(request: Request):
        require_admin(request)
        return database.list_products(include_archived=request.query_params.get("archived") == "true")

    @router.post("/api/products")
    async def create_product_api(request: Request):
        require_admin(request)
        try:
            return database.save_product(await request.json())
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/api/products/{product_id}")
    async def update_product_api(product_id: int, request: Request):
        require_admin(request)
        try:
            return database.save_product(await request.json(), product_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Product not found") from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/products/{product_id}")
    async def archive_product_api(product_id: int, request: Request, permanent: bool = False):
        require_admin(request)
        if permanent:
            if not database.delete_product(product_id):
                raise HTTPException(status_code=404, detail="Product not found")
            return {"deleted": True}
        if not database.archive_product(product_id):
            raise HTTPException(status_code=404, detail="Product not found")
        return {"archived": True}

    @router.post("/api/products/{product_id}/restore")
    async def restore_product_api(product_id: int, request: Request):
        require_admin(request)
        if not database.restore_product(product_id):
            raise HTTPException(status_code=404, detail="Archived product not found")
        return {"restored": True}

    @router.get("/api/categories")
    async def categories_api(request: Request):
        require_admin(request)
        return database.list_categories()

    @router.post("/api/categories")
    async def create_category_api(request: Request):
        require_admin(request)
        try:
            return database.save_category(await request.json())
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/api/categories/{category_id}")
    async def update_category_api(category_id: int, request: Request):
        require_admin(request)
        try:
            return database.save_category(await request.json(), category_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Category not found") from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/categories/{category_id}")
    async def delete_category_api(category_id: int, request: Request):
        require_admin(request)
        try:
            if not database.delete_category(category_id):
                raise HTTPException(status_code=404, detail="Category not found")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"deleted": True}

    @router.post("/api/orders/{order_id}/notifications/retry")
    async def retry_order_notification_api(order_id: str, request: Request):
        require_admin(request)
        order = database.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        kind = "acceptance" if order.get("status") == "accepted" else "rejection" if order.get("status") == "rejected" else ""
        if not kind:
            raise HTTPException(status_code=409, detail="Only accepted or rejected orders have customer notifications")
        await deliver_order_notification(order, kind)
        return database.get_order(order_id)

    @router.get("/api/customizations")
    async def customizations_api(request: Request):
        require_admin(request)
        return database.list_customizations()

    @router.post("/api/customizations")
    async def create_customization_api(request: Request):
        require_admin(request)
        try:
            return database.save_customization(await request.json())
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/api/customizations/{option_id}")
    async def update_customization_api(option_id: int, request: Request):
        require_admin(request)
        try:
            return database.save_customization(await request.json(), option_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Customization not found") from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/customizations/{option_id}")
    async def delete_customization_api(option_id: int, request: Request):
        require_admin(request)
        if not database.delete_customization(option_id):
            raise HTTPException(status_code=404, detail="Customization not found")
        return {"deleted": True}

    return router
