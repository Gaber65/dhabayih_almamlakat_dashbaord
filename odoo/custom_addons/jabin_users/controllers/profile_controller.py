import base64
import json
import time
from odoo import http, _
from odoo.http import request
from odoo.exceptions import ValidationError
from odoo.addons.jabin_api.controllers import BaseApiController
from odoo.addons.jabin_core import ResponseBuilder
from odoo.addons.jabin_security.utils.token_auth import require_token
from odoo.addons.jabin_security import SecurityContext


def _get_auth_user_id() -> int:
    try:
        raw_header = request.httprequest.headers.get("Authorization", "")
        if raw_header:
            parts = raw_header.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == 'bearer':
                token = parts[1].strip()
                from odoo.addons.jabin_security.utils.jwt_utils import JWTUtils
                claims = JWTUtils.decode_token(token)
                uid = JWTUtils.get_user_id(claims)
                if uid:
                    return uid
    except Exception:
        pass
    return request.env.user.id


def _parse_request_data():
    content_type = request.httprequest.content_type or ""
    if "multipart/form-data" in content_type:
        vals = {k: v for k, v in request.httprequest.form.items()}
        uploaded = request.httprequest.files.get("avatar") or request.httprequest.files.get("image")
        if uploaded:
            raw = uploaded.read()
            if raw:
                vals["avatar"] = base64.b64encode(raw).decode("utf-8")
        return vals
    else:
        raw = request.httprequest.data
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise ValidationError(_("Invalid JSON payload."))


class ProfileController(BaseApiController):
    """Customer Profile REST API Controller."""

    @http.route(
        "/api/v1/me",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        cors="*",
    )
    def get_profile(self, **kwargs):
        """Get customer profile."""
        denied = require_token()
        if denied:
            return denied

        user_id = _get_auth_user_id()
        with self.handle() as ctx:
            user = request.env["res.users"].sudo().browse(user_id)
            if not user.exists():
                raise ValidationError(_("User profile not found."))

            default_addr = request.env["res.users.address"].sudo().search([("user_id", "=", user.id), ("is_default", "=", True)], limit=1)
            if not default_addr:
                default_addr = request.env["res.users.address"].sudo().search([("user_id", "=", user.id)], limit=1)

            partner_id = user.partner_id.id if user.partner_id else user.id
            avatar_url = self.build_image_url("res.partner", partner_id, "image_1920")

            resolved_phone = (
                user.phone
                or getattr(user, "mobile", None)
                or getattr(user, "recipient_phone", None)
                or (user.login if (user.login or "").startswith("+") else None)
            )
            ctx.set_body(ResponseBuilder.success(data={
                "id": user.id,
                "name": user.name,
                "email": user.email or user.login,
                "phone": resolved_phone,
                "avatar": avatar_url,
                "avatar_url": avatar_url,
                "user_type": user.user_type if hasattr(user, "user_type") else "customer",
                "status": user.status if hasattr(user, "status") else "active",
                "preferred_language": getattr(user, "preferred_language", "ar"),
                "preferred_theme": getattr(user, "preferred_theme", "light"),
                "push_notifications_enabled": getattr(user, "push_notifications_enabled", True),
                "loyalty_points": getattr(user, "loyalty_points", 0),
                "wallet_balance": float(getattr(user, "wallet_balance", 0.0) or 0.0),
                "balance": float(getattr(user, "wallet_balance", 0.0) or 0.0),
                "default_address": {
                    "id": default_addr.id,
                    "title": default_addr.title,
                    "city": default_addr.city,
                    "street": default_addr.street,
                } if default_addr else None,
            }, message=_("Profile retrieved successfully.")))
        return ctx.response

    @http.route(
        "/api/v1/me",
        type="http",
        auth="public",
        methods=["PUT"],
        csrf=False,
        cors="*",
    )
    def update_profile(self, **kwargs):
        """Update customer profile."""
        denied = require_token()
        if denied:
            return denied

        user_id = _get_auth_user_id()
        with self.handle() as ctx:
            user = request.env["res.users"].sudo().browse(user_id)
            if not user.exists():
                raise ValidationError(_("User profile not found."))

            data = _parse_request_data()
            vals = {}

            if "name" in data:
                vals["name"] = str(data["name"]).strip()
            if "phone" in data:
                clean_phone = str(data["phone"]).strip()
                vals["phone"] = clean_phone
                if "mobile" in user._fields:
                    vals["mobile"] = clean_phone
            if "email" in data and str(data["email"]).strip():
                vals["email"] = str(data["email"]).strip()
            if "preferred_language" in data:
                lang = str(data["preferred_language"]).lower()
                if lang in ["ar", "en"]:
                    vals["preferred_language"] = lang
            if "preferred_theme" in data:
                theme = str(data["preferred_theme"]).lower()
                if theme in ["light", "dark"]:
                    vals["preferred_theme"] = theme
            if "push_notifications_enabled" in data:
                val = data["push_notifications_enabled"]
                vals["push_notifications_enabled"] = val if isinstance(val, bool) else (str(val).lower() not in ("false", "0", "no"))

            avatar_raw = data.get("avatar") or data.get("image")
            if avatar_raw:
                try:
                    vals["image_1920"] = avatar_raw.encode("utf-8") if isinstance(avatar_raw, str) else avatar_raw
                except Exception:
                    pass

            if vals:
                user.write(vals)

            ctx.set_body(ResponseBuilder.success(data={
                "id": user.id,
                "name": user.name,
                "email": user.email or user.login,
                "phone": user.phone,
                "preferred_language": getattr(user, "preferred_language", "ar"),
                "preferred_theme": getattr(user, "preferred_theme", "light"),
                "push_notifications_enabled": getattr(user, "push_notifications_enabled", True),
            }, message=_("Profile updated successfully.")))
        return ctx.response

    @http.route(
        "/api/v1/me/wallet/topup/initiate",
        type="http",
        auth="public",
        methods=["POST", "OPTIONS"],
        csrf=False,
        cors="*",
    )
    def initiate_wallet_topup(self, **kwargs):
        """Create a real Moyasar hosted invoice for wallet top-up on Web/Mobile."""
        if request.httprequest.method == "OPTIONS":
            return request.make_response("", headers=[
                ("Access-Control-Allow-Origin", "*"),
                ("Access-Control-Allow-Methods", "POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Authorization, Content-Type"),
            ])

        denied = require_token()
        if denied:
            return denied

        user_id = _get_auth_user_id()
        with self.handle() as ctx:
            user = request.env["res.users"].sudo().browse(user_id)
            if not user.exists():
                raise ValidationError(_("User profile not found."))

            data = _parse_request_data()
            amount = float(data.get("amount") or 0)
            if amount < 10:
                raise ValidationError(_("الحد الأدنى لشحن المحفظة هو 10 ر.س."))

            callback_url = str(data.get("callback_url") or "").strip()
            back_url = str(data.get("back_url") or callback_url).strip()

            from ..services.moyasar_service import MoyasarService
            creds = MoyasarService._get_config(request.env)
            secret_key = creds.get("secret_key")
            if not secret_key:
                raise ValidationError(_("بوابة الدفع ميسر غير مفعّلة حالياً."))

            import requests as _req
            clean_callback = callback_url.split("?")[0] if callback_url else "https://zbayhalmmlkh.network/profile"
            payload = {
                "amount": int(round(amount * 100)),
                "currency": "SAR",
                "description": f"Wallet Top-Up - {user.name}",
                "callback_url": clean_callback,
                "success_url": callback_url or clean_callback,
                "back_url": back_url or clean_callback,
                "metadata": {
                    "type": "wallet_topup",
                    "user_id": str(user.id),
                    "amount_sar": f"{amount:.2f}",
                },
            }
            resp = _req.post(
                "https://api.moyasar.com/v1/invoices",
                json=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                auth=(secret_key, ""),
                timeout=20,
            )
            if resp.status_code not in (200, 201):
                try:
                    err_body = resp.json()
                    err_detail = err_body.get("message") or str(err_body.get("errors") or err_body)
                except Exception:
                    err_detail = resp.text[:200]
                import logging as _logging
                _logging.getLogger(__name__).error("Moyasar wallet top-up invoice failed (%s): %s", resp.status_code, err_detail)
                raise ValidationError(_("خطأ من ميسر (%s): %s") % (resp.status_code, err_detail))

            inv = resp.json()
            ctx.set_body(ResponseBuilder.success(data={
                "invoice_id": inv.get("id"),
                "payment_url": inv.get("url"),
                "amount": amount,
            }, message=_("Wallet top-up invoice created successfully.")))
        return ctx.response

    @http.route(
        "/api/v1/me/wallet/topup",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def wallet_topup(self, **kwargs):
        """Credit user's wallet balance / loyalty points after Moyasar payment confirmation."""
        denied = require_token()
        if denied:
            return denied

        user_id = _get_auth_user_id()
        with self.handle() as ctx:
            user = request.env["res.users"].sudo().browse(user_id)
            if not user.exists():
                raise ValidationError(_("User profile not found."))

            data = _parse_request_data()
            amount = float(data.get("amount") or 0)
            payment_id = str(data.get("payment_id") or "").strip()
            if amount <= 0:
                raise ValidationError(_("Top-up amount must be greater than zero."))

            current_wallet = float(getattr(user, "wallet_balance", 0.0) or 0.0)
            new_balance = round(current_wallet + amount, 2)
            user.sudo().write({"wallet_balance": new_balance})

            ctx.set_body(ResponseBuilder.success(data={
                "balance": new_balance,
                "wallet_balance": new_balance,
                "amount_added": amount,
                "payment_id": payment_id,
            }, message=_("Wallet topped up successfully.")))
        return ctx.response

    @http.route(
        "/api/v1/me",
        type="http",
        auth="public",
        methods=["DELETE"],
        csrf=False,
        cors="*",
    )
    def delete_account(self, **kwargs):
        """Permanently delete/anonymize the authenticated user's account and revoke sessions."""
        denied = require_token()
        if denied:
            return denied

        user_id = _get_auth_user_id()
        with self.handle() as ctx:
            user = request.env["res.users"].sudo().browse(user_id)
            if not user.exists():
                raise ValidationError(_("User profile not found."))

            env = request.env
            # 1. Revoke all refresh tokens
            if "jabin.refresh.token" in env:
                tokens = env["jabin.refresh.token"].sudo().search([
                    ("user_id", "=", user.id),
                    ("is_revoked", "=", False),
                ])
                if tokens:
                    tokens.revoke()

            # 2. Remove registered FCM devices
            if "jabin.device" in env:
                devices = env["jabin.device"].sudo().search([("user_id", "=", user.id)])
                if devices:
                    devices.unlink()

            # 3. Remove saved addresses
            if "res.users.address" in env:
                addresses = env["res.users.address"].sudo().search([("user_id", "=", user.id)])
                if addresses:
                    addresses.unlink()

            # 4. Remove pending OTPs for user's phone/email
            if "jabin.otp" in env:
                otp_domain = [("user_id", "=", user.id)]
                if user.phone:
                    otp_domain = ["|", ("phone", "=", user.phone)] + otp_domain
                if user.email:
                    otp_domain = ["|", ("email", "=", user.email)] + otp_domain
                otps = env["jabin.otp"].sudo().search(otp_domain)
                if otps:
                    otps.unlink()

            # 5. Anonymize PII and archive user + partner so account cannot be accessed again
            ts = int(time.time())
            deleted_login = f"deleted_{user.id}_{ts}"
            deleted_name = f"Deleted User #{user.id}"

            partner = user.partner_id
            user_vals = {
                "name": deleted_name,
                "login": deleted_login,
                "email": False,
                "phone": False,
                "image_1920": False,
                "active": False,
            }
            if hasattr(user, "status"):
                user_vals["status"] = "inactive"
            if hasattr(user, "recipient_phone"):
                user_vals["recipient_phone"] = False
            user.write(user_vals)

            if partner and partner.exists():
                partner_vals = {
                    "name": deleted_name,
                    "email": False,
                    "phone": False,
                    "mobile": False,
                    "image_1920": False,
                    "active": False,
                }
                partner.sudo().write(partner_vals)

            ctx.set_body(ResponseBuilder.success(
                data={"deleted": True},
                message=_("Account deleted successfully."),
            ))
        return ctx.response
