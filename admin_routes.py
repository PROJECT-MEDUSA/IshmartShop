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


def create_admin_router(database, apply_order_status, deliver_order_notification, notify_complaint_owner,
                        notify_complaint_customer, notify_new_order_owner, login_attempts, verify_session_token):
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
        return {
            "service_areas": database.get_business_setting("service_areas", ["Dharan"]),
            "shop_open": database.get_business_setting("shop_open", True),
            "shop_status_message": database.get_business_setting("shop_status_message", ""),
        }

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
        shop_open = payload.get("shop_open")
        status_message = payload.get("shop_status_message")
        if shop_open is not None and not isinstance(shop_open, bool):
            raise HTTPException(status_code=400, detail="Shop status must be true or false")
        if status_message is not None and (not isinstance(status_message, str) or len(status_message) > 300):
            raise HTTPException(status_code=400, detail="Shop status message must be 300 characters or fewer")
        database.set_business_setting("service_areas", areas)
        if shop_open is not None or status_message is not None:
            current_open = database.get_business_setting("shop_open", True)
            current_message = database.get_business_setting("shop_status_message", "")
            database.set_shop_status(
                current_open if shop_open is None else shop_open,
                current_message if status_message is None else status_message,
                actor="admin",
            )
        return {
            "service_areas": areas,
            "shop_open": database.get_business_setting("shop_open", True),
            "shop_status_message": database.get_business_setting("shop_status_message", ""),
        }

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
        payload = await request.json()
        requested_kind = str(payload.get("kind", "")).casefold()
        if requested_kind == "owner" or (not requested_kind and order.get("status") not in {"accepted", "rejected"}):
            await notify_new_order_owner(order_id)
            return database.get_order(order_id)
        kind = "acceptance" if order.get("status") == "accepted" else "rejection" if order.get("status") == "rejected" else ""
        if not kind:
            raise HTTPException(status_code=409, detail="This order has no customer status notification to retry")
        await deliver_order_notification(order, kind)
        return database.get_order(order_id)

    @router.get("/api/complaints")
    async def complaints_api(request: Request):
        require_admin(request)
        return database.list_complaints(
            status=request.query_params.get("status"),
            priority=request.query_params.get("priority"),
        )

    @router.get("/api/complaints/summary")
    async def complaint_summary_api(request: Request):
        require_admin(request)
        return database.complaint_summary()

    @router.get("/api/business-actions")
    async def business_actions_api(request: Request):
        require_admin(request)
        return database.list_business_action_events()

    @router.get("/api/complaints/{complaint_id}")
    async def complaint_detail_api(complaint_id: str, request: Request):
        require_admin(request)
        complaint = database.get_complaint(complaint_id)
        if not complaint:
            raise HTTPException(status_code=404, detail="Complaint not found")
        return complaint

    @router.patch("/api/complaints/{complaint_id}")
    async def update_complaint_api(complaint_id: str, request: Request):
        require_admin(request)
        payload = await request.json()
        if set(payload) - {"status", "resolution_notes"}:
            raise HTTPException(status_code=400, detail="Only status and resolution notes can be updated")
        previous = database.get_complaint(complaint_id)
        if not previous:
            raise HTTPException(status_code=404, detail="Complaint not found")
        try:
            complaint = database.update_complaint(
                complaint_id,
                status=payload.get("status"),
                resolution_notes=payload.get("resolution_notes"),
                actor="admin",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if (payload.get("status") or "").upper() in {"RESOLVED", "CLOSED"} and previous["status"] not in {"RESOLVED", "CLOSED"}:
            await notify_complaint_customer(complaint_id)
            complaint = database.get_complaint(complaint_id)
        return complaint

    @router.post("/api/complaints/{complaint_id}/notifications/retry")
    async def retry_complaint_notification_api(complaint_id: str, request: Request):
        require_admin(request)
        complaint = database.get_complaint(complaint_id)
        if not complaint:
            raise HTTPException(status_code=404, detail="Complaint not found")
        payload = await request.json()
        kind = str(payload.get("kind", "owner"))
        if kind == "owner":
            await notify_complaint_owner(complaint_id)
        elif kind == "resolution" and complaint["status"] in {"RESOLVED", "CLOSED"}:
            await notify_complaint_customer(complaint_id)
        else:
            raise HTTPException(status_code=400, detail="Invalid notification retry request")
        return database.get_complaint(complaint_id)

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
