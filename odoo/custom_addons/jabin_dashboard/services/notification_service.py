# notification_service.py
import json
from typing import Dict, Any, List, Optional
from odoo import models, api, fields, _
from odoo.exceptions import ValidationError

from ..validators.device_validator import DeviceValidator
from ..validators.notification_validator import NotificationValidator
from .firebase_service import FirebaseService
from odoo.addons.jabin_core import JabinLogger

_logger = JabinLogger.get("notification.service")


class NotificationService(models.AbstractModel):
    _name = 'jabin.notification.service'
    _description = 'Dhabayih Lmamlaka Notification Management Service'

    # --- Device Management Methods ---
    @api.model
    def register_device(self, env, customer_id: int, device_vals: Dict[str, Any]):
        """Register or update a customer device token."""
        DeviceValidator.validate_register(device_vals)

        customer = env['res.users'].sudo().browse(customer_id)
        if not customer.exists():
            raise ValidationError(_("Customer not found."))

        fcm_token = str(device_vals['fcm_token']).strip()
        device = env['jabin.device'].sudo().search([('fcm_token', '=', fcm_token)], limit=1)

        vals = {
            'user_id': customer.id,
            'device_name': device_vals.get('device_name', 'Mobile Device'),
            'device_type': device_vals.get('device_type', 'android'),
            'app_version': device_vals.get('app_version'),
            'os_version': device_vals.get('os_version'),
            'language': device_vals.get('language', 'en'),
            'timezone': device_vals.get('timezone', 'UTC'),
            'is_active': True,
            'last_seen': fields.Datetime.now(),
            'updated_at': fields.Datetime.now()
        }

        if device:
            device.sudo().write(vals)
        else:
            if 'uuid' in device_vals and device_vals['uuid']:
                vals['uuid'] = device_vals['uuid']
            vals['fcm_token'] = fcm_token
            device = env['jabin.device'].sudo().create(vals)

        # Deactivate older active tokens for the same user & device_type to prevent duplicate push notifications
        older_devices = env['jabin.device'].sudo().search([
            ('user_id', '=', customer.id),
            ('device_type', '=', vals['device_type']),
            ('is_active', '=', True),
            ('id', '!=', device.id),
        ])
        if older_devices:
            older_devices.sudo().write({'is_active': False})

        _logger.info(f"Registered device ID {device.id} for user ID {customer.id}")
        return device

    @api.model
    def update_token(self, env, customer_id: int, old_token_or_uuid: Optional[str], new_token: str):
        """Update FCM token for existing customer device."""
        DeviceValidator.validate_update_token(new_token)

        clean_new = new_token.strip()
        device = False

        if old_token_or_uuid:
            clean_old = old_token_or_uuid.strip()
            device = env['jabin.device'].sudo().search([
                '|', ('fcm_token', '=', clean_old), ('uuid', '=', clean_old),
                ('user_id', '=', customer_id)
            ], limit=1)

        if not device:
            device = env['jabin.device'].sudo().search([
                ('user_id', '=', customer_id),
                ('is_active', '=', True)
            ], order='last_seen desc', limit=1)

        if device:
            device.sudo().write({
                'fcm_token': clean_new,
                'is_active': True,
                'last_seen': fields.Datetime.now(),
                'updated_at': fields.Datetime.now()
            })
            return device
        else:
            # Create device if not found
            return self.register_device(env, customer_id, {'fcm_token': clean_new, 'device_type': 'android'})

    @api.model
    def logout_device(self, env, customer_id: int, token_or_uuid: Optional[str] = None):
        """Deactivate customer device on logout."""
        domain = [('user_id', '=', customer_id)]
        if token_or_uuid:
            clean = token_or_uuid.strip()
            domain.append(('|', ('fcm_token', '=', clean), ('uuid', '=', clean)))

        devices = env['jabin.device'].sudo().search(domain)
        if devices:
            devices.deactivate()
            _logger.info(f"Deactivated {len(devices)} device(s) for user ID {customer_id} on logout.")
        return True

    # --- Notification Dispatcher Methods ---
    @api.model
    def send_to_user(
        self,
        env,
        user_id: int,
        title: str,
        body: str,
        notification_type: str = 'system',
        deep_link: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        order_id: Optional[int] = None,
        priority: str = 'normal',
        image_url: Optional[str] = None
    ):
        """Send push notification to all active devices of a customer and save history record."""
        payload_vals = {
            'title': title,
            'body': body,
            'notification_type': notification_type,
            'priority': priority
        }
        NotificationValidator.validate_send(payload_vals)

        customer = env['res.users'].sudo().browse(user_id)
        if not customer.exists():
            _logger.warning(f"Cannot send notification: User ID {user_id} not found.")
            return False

        if hasattr(customer, 'push_notifications_enabled') and not customer.push_notifications_enabled:
            _logger.info(f"Notification skipped: User ID {user_id} has push notifications disabled.")
            return False

        full_data = dict(data or {})
        if deep_link:
            full_data['deep_link'] = deep_link
        if order_id:
            full_data['order_id'] = str(order_id)
        if 'type' not in full_data:
            full_data['type'] = notification_type

        # Create history record
        notif = env['jabin.notification'].sudo().create({
            'user_id': customer.id,
            'title': title,
            'body': body,
            'image_url': image_url,
            'notification_type': notification_type,
            'priority': priority,
            'deep_link': deep_link,
            'data_json': json.dumps(full_data),
            'status': 'pending',
            'order_id': order_id,
            'created_by': env.user.id if env.user else False
        })

        active_devices = env['jabin.device'].sudo().search([
            ('user_id', '=', customer.id),
            ('is_active', '=', True)
        ])

        if not active_devices:
            _logger.info(f"User ID {customer.id} has no active FCM devices. Notification saved in history as pending.")
            return notif

        tokens = list(dict.fromkeys([t for t in active_devices.mapped('fcm_token') if t]))
        if not tokens:
            return notif

        full_data['notification_id'] = str(notif.id)

        if len(tokens) == 1:
            success = env['jabin.firebase.service'].send(
                env=env,
                token=tokens[0],
                title=title,
                body=body,
                data=full_data,
                image_url=image_url
            )
            if success:
                notif.mark_as_sent()
            else:
                notif.mark_as_failed("FCM send failed.")
        else:
            result = env['jabin.firebase.service'].send_multicast(
                env=env,
                tokens=tokens,
                title=title,
                body=body,
                data=full_data,
                image_url=image_url
            )
            if result.get('success_count', 0) > 0:
                notif.mark_as_sent()
            else:
                notif.mark_as_failed("FCM multicast failed.")

        return notif

    @api.model
    def send_to_admins(
        self,
        env,
        title: str,
        body: str,
        required_permission: Optional[str] = None,
        notification_type: str = 'admin',
        deep_link: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        order_id: Optional[int] = None,
        priority: str = 'high',
        **kwargs
    ):
        """Send push notification to Admin mobile application users and FCM topic."""
        full_data = dict(data or {})
        if order_id:
            full_data['order_id'] = str(order_id)
        if 'type' not in full_data:
            full_data['type'] = 'new_order'
        full_data['click_action'] = 'FLUTTER_NOTIFICATION_CLICK'

        # 1. FCM topic push notification to 'admin_orders' (received by Flutter admin listener)
        try:
            env['jabin.firebase.service'].send_topic(
                env=env,
                topic='admin_orders',
                title=title,
                body=body,
                data=full_data
            )
        except Exception as exc:
            _logger.warning("FCM topic notification to admin_orders failed: %s", exc)

        # 2. Find admin / staff users
        admin_users = env['res.users'].sudo().search([
            '|', '|',
            ('user_type', 'in', ['admin', 'staff']),
            ('groups_id.name', 'ilike', 'Administrator'),
            ('id', '=', 2)
        ])

        system_group = env.ref('base.group_system', raise_if_not_found=False)
        if system_group:
            admin_users |= system_group.users

        created_any = False
        for admin in admin_users:
            try:
                self.send_to_user(
                    env=env,
                    user_id=admin.id,
                    title=title,
                    body=body,
                    notification_type=notification_type,
                    deep_link=deep_link,
                    data=full_data,
                    order_id=order_id,
                    priority='high'
                )
                created_any = True
            except Exception as e:
                _logger.warning("Failed sending admin notification to user %s: %s", admin.id, e)

        # 3. Live WebSocket Toast notification in Odoo Web Client (bus.bus)
        try:
            bus_bus = env['bus.bus'].sudo()
            toast_data = {
                'type': 'warning',
                'title': title,
                'message': body,
                'sticky': True,
            }
            # Send to broadcast so every open admin session receives the live toast
            bus_bus._sendone('broadcast', 'simple_notification', toast_data)
            bus_bus._sendone('broadcast', 'jabin_order_event', {
                'order_id': order_id,
                'title': title,
                'message': body,
            })
            for admin in admin_users:
                if admin.partner_id:
                    bus_bus._sendone(admin.partner_id, 'simple_notification', toast_data)
                    bus_bus._sendone(admin.partner_id, 'jabin_order_event', {
                        'order_id': order_id,
                        'title': title,
                        'message': body,
                    })
        except Exception as bus_err:
            _logger.warning("Failed to dispatch real-time bus notification to Odoo web: %s", bus_err)

        # 4. Fallback: Save store notification with user_id=False so AdminNotificationsSheet always sees it
        if not created_any:
            try:
                env['jabin.notification'].sudo().create({
                    'user_id': False,
                    'title': title,
                    'body': body,
                    'notification_type': notification_type,
                    'priority': 'high',
                    'deep_link': deep_link,
                    'data_json': json.dumps(full_data),
                    'status': 'sent',
                    'order_id': order_id,
                })
            except Exception as e:
                _logger.warning("Failed creating fallback admin notification: %s", e)

        return True

    @api.model
    def broadcast(
        self,
        env,
        topic_or_all: str,
        title: str,
        body: str,
        notification_type: str = 'offer',
        deep_link: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        image_url: Optional[str] = None
    ):
        """Broadcast push notification to topic or all active users."""
        full_data = dict(data or {})
        if deep_link:
            full_data['deep_link'] = deep_link

        # Record broadcast in notification history
        notif_id = None
        try:
            with env.cr.savepoint():
                notif_rec = env['jabin.notification'].sudo().create({
                    'title': title,
                    'body': body,
                    'notification_type': notification_type or 'system',
                    'deep_link': deep_link or '',
                    'status': 'sent',
                    'user_id': False,
                    'image_url': image_url or '',
                })
                notif_id = notif_rec.id
        except Exception as e:
            _logger.warning("Failed to record broadcast in history: %s", e)

        if notif_id:
            full_data['notification_id'] = str(notif_id)

        topic_name = 'all'
        if topic_or_all and topic_or_all.startswith('topic:'):
            topic_name = topic_or_all.split(':', 1)[1]
        elif topic_or_all and topic_or_all != 'all':
            topic_name = topic_or_all

        # Deduplicated active device tokens (avoid sending BOTH topic + multicast to the same phone)
        devices = env['jabin.device'].sudo().search([('is_active', '=', True)])
        tokens = list(dict.fromkeys([d.fcm_token for d in devices if d.fcm_token]))

        if topic_name == 'all' and tokens:
            result = env['jabin.firebase.service'].send_multicast(
                env=env,
                tokens=tokens,
                title=title,
                body=body,
                data=full_data,
                image_url=image_url
            )
            return result or True

        # Specific topic or fallback when no individual tokens are registered
        topic_result = env['jabin.firebase.service'].send_topic(
            env=env,
            topic=topic_name,
            title=title,
            body=body,
            data=full_data,
            image_url=image_url
        )
        return topic_result or True

    # --- Business Event Notifications ---
    @api.model
    def send_order_created(self, env, order):
        """Notification triggered when a new order is created."""
        title = _("طلب جديد قيد المراجعة")
        body = _("تم إنشاء طلبك رقم #%s بنجاح وجارٍ مراجعته والتجهيز.") % order.name
        deep_link = f"jabin://orders/{order.id}"
        customer_data = {
            'order_id': str(order.id),
            'status': order.state,
            'type': 'order_status',
            'order_name': order.name,
            'total': str(order.total)
        }

        # Customer notification
        if order.customer_id:
            try:
                self.send_to_user(
                    env=env,
                    user_id=order.customer_id.id,
                    title=title,
                    body=body,
                    notification_type='order',
                    deep_link=deep_link,
                    data=customer_data,
                    order_id=order.id
                )
            except Exception as e:
                _logger.warning("Failed to send customer order notification: %s", e)

        # Admin alert
        customer_name = order.customer_id.name if order.customer_id else _("عميل")
        admin_title = _("طلب جديد وارد! 🥩")
        admin_body = _("طلب جديد #%s من العميل %s بقيمة %s ر.س") % (
            order.name,
            customer_name,
            f"{order.total:.2f}"
        )
        admin_data = {
            'order_id': str(order.id),
            'status': order.state,
            'type': 'new_order',
            'order_name': order.name,
            'customer_name': customer_name,
            'total': str(order.total)
        }
        try:
            self.send_to_admins(
                env=env,
                title=admin_title,
                body=admin_body,
                required_permission='orders_manage',
                notification_type='admin',
                deep_link=deep_link,
                data=admin_data,
                order_id=order.id
            )
        except Exception as e:
            _logger.warning("Failed to send admin order notification: %s", e)

    @api.model
    def send_order_status_changed(self, env, order, new_state: str):
        """Notification triggered when an order changes status."""
        status_map = {
            'confirmed': (_("تم تأكيد الطلب"), _("تم تأكيد طلبك رقم #%s بنجاح وجارٍ متابعته.") % order.name),
            'preparing': (_("جارٍ تجهيز الطلب"), _("طلبك رقم #%s قيد التجهيز والذبح والتقطيع الآن.") % order.name),
            'ready_pickup': (_("الطلب جاهز للاستلام"), _("طلبك رقم #%s جاهز للاستلام من الفرع الآن.") % order.name),
            'out_delivery': (_("الطلب في طريقه إليك"), _("خرج طلبك رقم #%s مع المندوب المبرد للتوصيل.") % order.name),
            'delivered': (_("تم توصيل الطلب بنجاح"), _("تم تسليم طلبك رقم #%s بنجاح. بالعافية!") % order.name),
            'cancelled': (_("تم إلغاء الطلب"), _("تم إلغاء طلبك رقم #%s.") % order.name),
            'refunded': (_("تم استرجاع مبلغ الطلب"), _("تم استرجاع مبلغ طلبك رقم #%s بنجاح.") % order.name),
        }

        if new_state not in status_map:
            return

        title, body = status_map[new_state]
        deep_link = f"jabin://orders/{order.id}"
        data = {'order_id': str(order.id), 'status': new_state}

        # Customer Notification
        self.send_to_user(
            env=env,
            user_id=order.customer_id.id,
            title=title,
            body=body,
            notification_type='order',
            deep_link=deep_link,
            data=data,
            order_id=order.id
        )

        # Admin Alerts for Cancelled / Refunded
        if new_state in ('cancelled', 'refunded'):
            state_ar = "ملغي" if new_state == "cancelled" else "مسترجع"
            admin_title = _("تحديث حالة طلب (%s)") % state_ar
            admin_body = _("الطلب رقم #%s للعميل %s أصبح %s.") % (order.name, order.customer_id.name, state_ar)
            self.send_to_admins(
                env=env,
                title=admin_title,
                body=admin_body,
                required_permission='orders_manage',
                notification_type='admin',
                deep_link=deep_link,
                data=data
            )

    @api.model
    def send_new_offer(self, env, offer_title: str, offer_desc: str, deep_link: Optional[str] = None):
        """Broadcast new promotion offer notification."""
        title = offer_title or _("عرض خاص جديد!")
        body = offer_desc or _("اكتشف أحدث العروض الحصرية من ذبائح المملكة.")
        link = deep_link or "jabin://offers"
        self.broadcast(env, topic_or_all='topic:offers', title=title, body=body, notification_type='offer', deep_link=link)

    @api.model
    def send_new_banner(self, env, banner):
        """Notification for new banner promo."""
        title = getattr(banner, 'name', None) or getattr(banner, 'title', None) or _("جديد ذبائح المملكة!")
        body = getattr(banner, 'description', None) or _("تصفح أحدث العروض والمنتجات الطازجة اليوم.")
        deep_link = f"jabin://banners/{banner.id}" if hasattr(banner, 'id') else "jabin://home"
        self.broadcast(env, topic_or_all='topic:all', title=title, body=body, notification_type='banner', deep_link=deep_link)

    @api.model
    def send_new_product(self, env, product):
        """Notification for newly arrived product."""
        title = _("منتج جديد متوفر الآن!")
        body = _("اكتشف منتجنا الجديد: %s.") % (product.display_name if hasattr(product, 'display_name') else product.name)
        deep_link = f"jabin://products/{product.id}"
        self.broadcast(env, topic_or_all='topic:all', title=title, body=body, notification_type='product', deep_link=deep_link)

    @api.model
    def send_new_category(self, env, category):
        """Notification for new category."""
        title = _("قسم جديد في المتجر!")
        body = _("تصفح قسمنا الجديد الآن: %s.") % (category.name)
        deep_link = f"jabin://categories/{category.id}" if hasattr(category, 'id') else "jabin://home"
        self.broadcast(env, topic_or_all='topic:all', title=title, body=body, notification_type='category', deep_link=deep_link)

    @api.model
    def send_coupon(self, env, coupon, customer_id: Optional[int] = None):
        """Notification for coupon availability."""
        title = _("كود خصم جديد متاح لك!")
        body = _("استخدم كود الخصم '%s' للحصول على خصم فوري في طلبك القادم.") % coupon.code
        deep_link = f"jabin://coupons/{coupon.code}"

        if customer_id:
            self.send_to_user(env, customer_id, title, body, notification_type='coupon', deep_link=deep_link)
        else:
            self.broadcast(env, topic_or_all='topic:all', title=title, body=body, notification_type='coupon', deep_link=deep_link)

    @api.model
    def send_loyalty_points(self, env, customer_id: int, points: int, action_type: str = 'earn'):
        """Notification for loyalty points changes."""
        if action_type == 'earn':
            title = _("تمت إضافة نقاط ولاء!")
            body = _("مبروك! حصلت على %s نقطة ولاء من طلبك الأخير.") % points
        else:
            title = _("تم استبدال نقاط الولاء")
            body = _("تم استبدال %s نقطة ولاء للحصول على خصم مباشر على طلبك.") % points

        deep_link = "jabin://loyalty"
        self.send_to_user(
            env=env,
            user_id=customer_id,
            title=title,
            body=body,
            notification_type='loyalty',
            deep_link=deep_link,
            data={'points': points, 'action': action_type}
        )

    @api.model
    def send_payment_success(self, env, order, tx=None):
        """Notification for payment success."""
        # 1. Customer notification
        title = _("تم سداد الطلب بنجاح")
        body = _("تم استلام دفعة بقيمة %s ر.س للطلب رقم #%s بنجاح.") % (f"{order.total:.2f}", order.name)
        deep_link = f"jabin://orders/{order.id}"
        if order.customer_id:
            try:
                self.send_to_user(env, order.customer_id.id, title, body, notification_type='payment', deep_link=deep_link, order_id=order.id)
            except Exception as e:
                _logger.warning("Failed sending payment success to customer: %s", e)

        # 2. Live Admin alert for Odoo Web Client (bus.bus) and Admin Mobile
        customer_name = order.customer_id.name if order.customer_id else _("عميل")
        payment_code = getattr(order.payment_method_id, 'code', 'online') if hasattr(order, 'payment_method_id') else 'online'
        admin_title = _("تم سداد الطلب بنجاح! 💳")
        admin_body = _("تم سداد الطلب #%s بقيمة %s ر.س بنجاح بواسطة %s (العميل: %s)") % (
            order.name,
            f"{order.total:.2f}",
            payment_code.upper(),
            customer_name
        )
        try:
            self.send_to_admins(
                env=env,
                title=admin_title,
                body=admin_body,
                required_permission='orders_manage',
                notification_type='admin',
                deep_link=deep_link,
                data={
                    'order_id': str(order.id),
                    'type': 'payment_success',
                    'order_name': order.name,
                    'customer_name': customer_name,
                    'total': str(order.total)
                },
                order_id=order.id,
                priority='high'
            )
        except Exception as e:
            _logger.warning("Failed sending payment success notification to admins: %s", e)

    @api.model
    def send_payment_failed(self, env, order, tx=None):
        """Notification for payment failure."""
        title = _("Payment Failed")
        body = _("Payment attempt for order #%s failed. Please retry your payment.") % order.name
        deep_link = f"jabin://orders/{order.id}/pay"

        # Customer alert
        self.send_to_user(env, order.customer_id.id, title, body, notification_type='payment', deep_link=deep_link, order_id=order.id, priority='high')

        # Admin alert
        admin_title = _("Payment Failed Alert")
        admin_body = _("Payment failed for order #%s (Customer: %s).") % (order.name, order.customer_id.name)
        self.send_to_admins(env, admin_title, admin_body, required_permission='payments_manage', notification_type='admin', deep_link=deep_link)

    @api.model
    def mark_as_read(self, env, user_id: int, notification_id: int):
        """Mark a notification as read."""
        notif = env['jabin.notification'].sudo().browse(notification_id)
        if not notif.exists() or notif.user_id.id != user_id:
            raise ValidationError(_("Notification not found."))
        notif.mark_as_read()
        return notif

    @api.model
    def cleanup_invalid_tokens(self, env):
        """Routine cleanup of inactive device records older than 90 days."""
        threshold = fields.Datetime.subtract(fields.Datetime.now(), days=90)
        inactive = env['jabin.device'].sudo().search([
            ('is_active', '=', False),
            ('updated_at', '<', threshold)
        ])
        count = len(inactive)
        inactive.unlink()
        _logger.info(f"Cleaned up {count} inactive device records older than 90 days.")
        return count
