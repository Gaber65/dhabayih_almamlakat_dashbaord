from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class JabinCart(models.Model):
    _name = 'jabin.cart'
    _description = 'Dhabayih Lmamlaka Shopping Cart'
    _order = 'id desc'

    # --- Core Fields ---
    customer_id = fields.Many2one(
        'res.users',
        string='Customer',
        required=True,
        index=True,
        ondelete='cascade',
        domain="[('user_type', 'in', ['individual', 'business'])]"
    )
    status = fields.Selection([
        ('active', 'Active'),
        ('checked_out', 'Checked Out'),
        ('cancelled', 'Cancelled'),
        ('expired', 'Expired')
    ], string='Status', default='active', required=True, index=True)

    created_date = fields.Datetime(
        string='Created Date',
        default=fields.Datetime.now,
        required=True,
        readonly=True
    )
    updated_date = fields.Datetime(
        string='Updated Date',
        default=fields.Datetime.now,
        readonly=True
    )

    currency_id = fields.Many2one(
        'res.currency',
        string='Currency',
        default=lambda self: self.env.company.currency_id.id,
        required=True
    )


    delivery_address_id = fields.Many2one(
        'res.users.address',
        string='Delivery Address'
    )
    delivery_type = fields.Selection([
        ('delivery', 'Home Delivery'),
        ('pickup', 'Store Pickup')
    ], string='Delivery Type', default='delivery')
    branch_id = fields.Many2one(
        'jabin.branch',
        string='Pickup Branch',
        ondelete='restrict'
    )
    delivery_fee = fields.Monetary(
        string='Delivery Fee',
        default=0.0,
        currency_field='currency_id'
    )
    slaughter_date = fields.Date(string='Slaughter Date')
    slaughter_time = fields.Char(string='Slaughter Time')
    notes = fields.Text(string='Notes')

    # --- Computed Fields ---
    line_ids = fields.One2many(
        'jabin.cart.line',
        'cart_id',
        string='Cart Lines',
        copy=True
    )

    line_count = fields.Integer(
        string='Line Count',
        compute='_compute_line_count',
        store=True
    )
    total_quantity = fields.Float(
        string='Total Quantity',
        compute='_compute_totals',
        store=True
    )
    subtotal = fields.Monetary(
        string='Subtotal',
        compute='_compute_totals',
        store=True,
        currency_field='currency_id'
    )
    discount_amount = fields.Monetary(
        string='Discount Amount',
        compute='_compute_totals',
        store=True,
        currency_field='currency_id'
    )
    tax_amount = fields.Monetary(
        string='Tax Amount',
        compute='_compute_totals',
        store=True,
        currency_field='currency_id'
    )
    grand_total = fields.Monetary(
        string='Grand Total',
        compute='_compute_totals',
        store=True,
        currency_field='currency_id'
    )

    checked_out_order_id = fields.Many2one(
        'jabin.order',
        string='Checked Out Order',
        readonly=True
    )

    # --- Computed Methods ---
    @api.depends('line_ids')
    def _compute_line_count(self):
        for cart in self:
            cart.line_count = len(cart.line_ids)

    @api.depends('line_ids.price_subtotal', 'line_ids.discount_amount',
                 'line_ids.tax_amount', 'delivery_fee')
    def _compute_totals(self):
        for cart in self:
            lines = cart.line_ids
            cart.subtotal = sum(lines.mapped('price_subtotal'))
            cart.discount_amount = sum(lines.mapped('discount_amount'))
            cart.tax_amount = sum(lines.mapped('tax_amount'))
            cart.total_quantity = sum(lines.mapped('quantity'))
            # line.price_subtotal is already net of line.discount_amount and includes cutting/packaging extras
            cart.grand_total = cart.subtotal + cart.tax_amount

    # --- ORM Overrides ---
    def write(self, vals):
        """Update updated_date on any write."""
        if 'updated_date' not in vals:
            vals['updated_date'] = fields.Datetime.now()
        return super().write(vals)

    def unlink(self):
        """Prevent deletion of checked out carts."""
        for cart in self:
            if cart.status == 'checked_out':
                raise ValidationError(
                    _("Cannot delete a checked out cart.")
                )
        return super().unlink()

    # --- Business Methods ---
    def _check_modifiable(self):
        self.ensure_one()
        if self.status != 'active':
            raise ValidationError(
                _("Only active carts can be modified.")
            )

    def _resolve_and_validate_size(self, product, size_id):
        """Validate selected size against the product's active sizes (dashboard is source of truth)."""
        active_sizes = product.with_context(active_test=False).size_ids.filtered(lambda s: s.active).sorted(key=lambda s: (s.sequence, s.id))
        if size_id:
            try:
                sid = int(size_id)
            except (ValueError, TypeError):
                raise ValidationError(_("معرف الحجم غير صالح."))
            size_obj = self.env['jabin.product.size'].sudo().with_context(active_test=False).browse(sid)
            if not size_obj.exists() or not size_obj.active or size_obj.product_id.id != product.id:
                raise ValidationError(
                    _("عذراً، الحجم المختار للمنتج '%s' لم يعد متاحاً. يرجى تحديث الصفحة واختيار حجم متاح.") % product.name
                )
            return size_obj
        if active_sizes:
            default_size = active_sizes.filtered(lambda s: s.is_default)[:1]
            return default_size or active_sizes[:1]
        return None

    def _compute_effective_product_price(self, product, size_obj=None):
        """Compute effective base price and discount percent for a product or size."""
        raw_price = float(size_obj.price if (size_obj and size_obj.exists()) else (product.selling_price or 0.0))
        discount = 0.0
        if product.is_on_offer and product.selling_price > 0 and product.offer_price < product.selling_price:
            discount = round(((product.selling_price - product.offer_price) / product.selling_price) * 100.0, 2)
        elif product.is_on_offer and product.discount_type == 'percentage' and product.discount_value > 0:
            discount = float(product.discount_value)
        return raw_price, discount

    def add_product(self, product_id, quantity=1.0, cutting_option_id=None, packaging_ids=None, excluded_part_ids=None, notes=None, size_id=None):
        """Add a product to the cart with optional customization options."""
        self.ensure_one()
        self._check_modifiable()

        product = self.env['jabin.product'].sudo().browse(product_id)
        if not product.exists():
            raise ValidationError(_("Product not found."))
        if not product.active:
            raise ValidationError(_("Product is inactive."))
        if not product.is_available:
            raise ValidationError(_("Product is not available."))

        size_obj = self._resolve_and_validate_size(product, size_id)
        resolved_size_id = size_obj.id if size_obj else False
        base_price, discount = self._compute_effective_product_price(product, size_obj)

        req_cut_id = int(cutting_option_id) if cutting_option_id else False
        req_pkg_ids = sorted(int(i) for i in (packaging_ids or []))
        req_exc_ids = sorted(int(i) for i in (excluded_part_ids or []))

        existing_line = self.line_ids.filtered(
            lambda l: (
                l.product_id.id == product_id
                and (l.size_id.id == resolved_size_id if resolved_size_id else not l.size_id)
                and ((l.cutting_option_id.id or False) == req_cut_id)
                and sorted(l.packaging_ids.ids) == req_pkg_ids
                and sorted(l.excluded_part_ids.ids) == req_exc_ids
            )
        )[:1]
        current_qty = existing_line.quantity if existing_line else 0.0
        total_qty = current_qty + quantity
        if product.stock_quantity and total_qty > product.stock_quantity:
            raise ValidationError(
                _("Requested quantity (%(requested)s) exceeds available stock (%(stock)s) for product '%(product)s'.") % {
                    'requested': total_qty,
                    'stock': product.stock_quantity,
                    'product': product.name
                }
            )

        if existing_line:
            vals = {
                'quantity': existing_line.quantity + quantity,
                'price_unit': base_price,
                'discount_percent': discount,
            }
            if cutting_option_id is not None:
                vals['cutting_option_id'] = cutting_option_id or False
            if packaging_ids is not None:
                vals['packaging_ids'] = [(6, 0, packaging_ids)]
            if excluded_part_ids is not None:
                vals['excluded_part_ids'] = [(6, 0, excluded_part_ids)]
            if notes is not None:
                vals['notes'] = notes
            existing_line.write(vals)
        else:
            line_vals = {
                'cart_id': self.id,
                'product_id': product_id,
                'size_id': resolved_size_id,
                'quantity': quantity,
                'price_unit': base_price,
                'discount_percent': discount,
                'tax_percent': 0.0,
                'cutting_option_id': cutting_option_id or False,
                'notes': notes or False,
            }
            if packaging_ids:
                line_vals['packaging_ids'] = [(6, 0, packaging_ids)]
            if excluded_part_ids:
                line_vals['excluded_part_ids'] = [(6, 0, excluded_part_ids)]

            self.env['jabin.cart.line'].sudo().create(line_vals)

        self.write({'updated_date': fields.Datetime.now()})
        return self

    def remove_product(self, product_id, size_id=None, line_id=None):
        """Remove a product or specific cart line from the cart."""
        self.ensure_one()
        self._check_modifiable()

        if line_id:
            line = self.line_ids.filtered(lambda l: l.id == int(line_id))
        elif size_id:
            line = self.line_ids.filtered(lambda l: l.product_id.id == product_id and l.size_id.id == int(size_id))
        else:
            line = self.line_ids.filtered(lambda l: l.product_id.id == product_id)
        if line:
            line.unlink()

        self.write({'updated_date': fields.Datetime.now()})
        return self

    def update_quantity(self, product_id, quantity, cutting_option_id=None, packaging_ids=None, excluded_part_ids=None, notes=None, size_id=None, line_id=None):
        """Update product quantity and customization options in the cart."""
        self.ensure_one()
        self._check_modifiable()

        if quantity <= 0:
            raise ValidationError(_("Quantity must be greater than zero."))

        product = self.env['jabin.product'].sudo().browse(product_id)
        if not product.exists():
            raise ValidationError(_("Product not found."))
        if not product.active:
            raise ValidationError(_("Product is inactive."))
        if not product.is_available:
            raise ValidationError(_("Product is not available."))

        if product.stock_quantity and quantity > product.stock_quantity:
            raise ValidationError(
                _("Requested quantity (%(requested)s) exceeds available stock (%(stock)s) for product '%(product)s'.") % {
                    'requested': quantity,
                    'stock': product.stock_quantity,
                    'product': product.name
                }
            )

        existing_line = self.env['jabin.cart.line']
        if line_id:
            existing_line = self.line_ids.filtered(lambda l: l.id == int(line_id))[:1]

        effective_size_id = size_id
        if not effective_size_id and existing_line and existing_line.size_id:
            effective_size_id = existing_line.size_id.id

        size_obj = self._resolve_and_validate_size(product, effective_size_id)
        resolved_size_id = size_obj.id if size_obj else False
        base_price, discount = self._compute_effective_product_price(product, size_obj)

        if not existing_line:
            existing_line = self.line_ids.filtered(
                lambda l: l.product_id.id == product_id and (l.size_id.id == resolved_size_id if resolved_size_id else not l.size_id)
            )[:1]
        if not existing_line and not size_id:
            existing_line = self.line_ids.filtered(lambda l: l.product_id.id == product_id)[:1]

        if existing_line:
            vals = {
                'quantity': quantity,
                'size_id': resolved_size_id,
                'price_unit': base_price,
                'discount_percent': discount,
            }
            if cutting_option_id is not None:
                vals['cutting_option_id'] = cutting_option_id or False
            if packaging_ids is not None:
                vals['packaging_ids'] = [(6, 0, packaging_ids)]
            if excluded_part_ids is not None:
                vals['excluded_part_ids'] = [(6, 0, excluded_part_ids)]
            if notes is not None:
                vals['notes'] = notes
            existing_line.write(vals)
        else:
            line_vals = {
                'cart_id': self.id,
                'product_id': product_id,
                'size_id': resolved_size_id,
                'quantity': quantity,
                'price_unit': base_price,
                'discount_percent': discount,
                'tax_percent': 0.0,
                'cutting_option_id': cutting_option_id or False,
                'notes': notes or False,
            }
            if packaging_ids:
                line_vals['packaging_ids'] = [(6, 0, packaging_ids)]
            if excluded_part_ids:
                line_vals['excluded_part_ids'] = [(6, 0, excluded_part_ids)]

            self.env['jabin.cart.line'].sudo().create(line_vals)

        self.write({'updated_date': fields.Datetime.now()})
        return self

    def increase_quantity(self, product_id):
        """Increase product quantity by 1."""
        self.ensure_one()
        self._check_modifiable()
        
        existing_line = self.line_ids.filtered(lambda l: l.product_id.id == product_id)
        if existing_line:
            new_qty = existing_line.quantity + 1.0
            if existing_line.product_id.stock_quantity and new_qty > existing_line.product_id.stock_quantity:
                raise ValidationError(
                    _("Requested quantity (%(requested)s) exceeds available stock (%(stock)s) for product '%(product)s'.") % {
                        'requested': new_qty,
                        'stock': existing_line.product_id.stock_quantity,
                        'product': existing_line.product_id.name
                    }
                )
            existing_line.write({'quantity': new_qty})
            self.write({'updated_date': fields.Datetime.now()})
        else:
            self.add_product(product_id, 1.0)
        return self

    def decrease_quantity(self, product_id):
        """Decrease product quantity by 1."""
        self.ensure_one()
        self._check_modifiable()
        
        existing_line = self.line_ids.filtered(lambda l: l.product_id.id == product_id)
        if existing_line:
            if existing_line.quantity > 1.0:
                existing_line.write({'quantity': existing_line.quantity - 1.0})
            else:
                existing_line.unlink()
            self.write({'updated_date': fields.Datetime.now()})
        return self

    def clear_cart(self):
        """Clear all items from the cart."""
        self.ensure_one()
        self._check_modifiable()
        self.line_ids.unlink()
        self.write({'updated_date': fields.Datetime.now()})
        return self

    def checkout(self):
        """Checkout the cart and create an order."""
        self.ensure_one()
        self._check_modifiable()
        
        if not self.line_ids:
            raise ValidationError(_("Cannot checkout an empty cart."))
            
        if not self.customer_id:
            raise ValidationError(_("Cart has no customer associated."))
            
        if self.customer_id.status not in ('active', 'pending'):
            raise ValidationError(_("Customer is not active."))
            
        for line in self.line_ids:
            if not line.product_id.active:
                raise ValidationError(_("Product %s is not active.") % line.product_id.name)
            if not line.product_id.is_available:
                raise ValidationError(_("Product %s is not available (out of stock).") % line.product_id.name)

        # Create order
        order_vals = {
            'customer_id': self.customer_id.id,
            'date': fields.Datetime.now(),
            'state': 'draft',
            'payment_status': 'pending',
            'currency_id': self.currency_id.id,
            'cart_id': self.id,
            'delivery_type': 'pickup' if self.delivery_type == 'pickup' else 'address',
            'branch_id': self.branch_id.id if self.branch_id else False,
            'delivery_fee': self.delivery_fee if self.delivery_type != 'pickup' else 0.0,
        }
        order = self.env['jabin.order'].sudo().create(order_vals)
        
        # Create order lines
        for line in self.line_ids:
            line_name = f"{line.product_id.display_name} ({line.size_id.name})" if line.size_id else line.product_id.display_name
            self.env['jabin.order.line'].sudo().create({
                'order_id': order.id,
                'product_id': line.product_id.id,
                'size_id': line.size_id.id if line.size_id else False,
                'name': line_name,
                'price_unit': line.price_unit,
                'quantity': line.quantity,
                'discount': line.discount_percent,
                'cutting_option_id': line.cutting_option_id.id if line.cutting_option_id else False,
                'packaging_id': line.packaging_ids.ids[0] if line.packaging_ids else False,
            })
            
        # Update cart status
        self.write({
            'status': 'checked_out',
            'checked_out_order_id': order.id
        })
        
        # Log customer activity
        self.customer_id.log_activity('checked_out', related_record=f'jabin.order,{order.id}')
        
        return order

    def get_summary(self):
        """Get cart summary as a dictionary."""
        self.ensure_one()
        return {
            'id': self.id,
            'status': self.status,
            'line_count': self.line_count,
            'lineCount': self.line_count,
            'total_quantity': self.total_quantity,
            'subtotal': self.subtotal,
            'discount_amount': self.discount_amount,
            'tax_amount': self.tax_amount,
            'delivery_fee': self.delivery_fee,
            'grand_total': self.grand_total,
            'delivery_type': self.delivery_type,
            'branch_id': self.branch_id.id if self.branch_id else None,
            'branch_name': self.branch_id.name if self.branch_id else None,
            'currency_id': self.currency_id.id if self.currency_id else None,
            'currency_symbol': 'ر.س',
            'lines': self.line_ids.get_summary_lines()
        }


class JabinCartLine(models.Model):
    _name = 'jabin.cart.line'
    _description = 'Dhabayih Lmamlaka Cart Line'
    _order = 'id asc'

    # --- Core Fields ---
    cart_id = fields.Many2one(
        'jabin.cart',
        string='Cart',
        required=True,
        ondelete='cascade',
        index=True
    )
    product_id = fields.Many2one(
        'jabin.product',
        string='Product',
        required=True,
        ondelete='restrict',
        index=True
    )
    quantity = fields.Float(
        string='Quantity',
        default=1.0,
        required=True
    )

    # --- Price Fields (snapshot from product at add time) ---
    price_unit = fields.Float(
        string='Unit Price',
        required=True,
        default=0.0
    )
    discount_percent = fields.Float(
        string='Discount (%)',
        default=0.0
    )
    tax_percent = fields.Float(
        string='Tax (%)',
        default=0.0
    )

    currency_id = fields.Many2one(
        'res.currency',
        related='cart_id.currency_id',
        store=True,
        readonly=True
    )

    # --- Computed Fields ---
    price_subtotal = fields.Monetary(
        string='Subtotal',
        compute='_compute_line_totals',
        store=True,
        currency_field='currency_id'
    )
    discount_amount = fields.Monetary(
        string='Discount Amount',
        compute='_compute_line_totals',
        store=True,
        currency_field='currency_id'
    )
    tax_amount = fields.Monetary(
        string='Tax Amount',
        compute='_compute_line_totals',
        store=True,
        currency_field='currency_id'
    )
    line_total = fields.Monetary(
        string='Line Total',
        compute='_compute_line_totals',
        store=True,
        currency_field='currency_id'
    )

    size_id = fields.Many2one(
        'jabin.product.size',
        string='Carcass Size',
        ondelete='set null'
    )
    cutting_option_id = fields.Many2one(
        'jabin.cutting.option',
        string='Cutting Option',
        ondelete='set null'
    )
    packaging_ids = fields.Many2many(
        'jabin.packaging',
        'jabin_cart_line_packaging_rel',
        'cart_line_id',
        'pkg_id',
        string='Packaging Options'
    )
    excluded_part_ids = fields.Many2many(
        'jabin.excluded.part',
        'jabin_cart_line_excluded_part_rel',
        'cart_line_id',
        'part_id',
        string='Excluded Parts'
    )
    notes = fields.Text(string='Notes')

    # --- Computed Methods ---
    @api.depends(
        'price_unit',
        'quantity',
        'discount_percent',
        'tax_percent',
        'cutting_option_id',
        'cutting_option_id.extra_price',
        'packaging_ids',
        'packaging_ids.extra_price',
    )
    def _compute_line_totals(self):
        for line in self:
            cutting_extra = float(getattr(line.cutting_option_id, 'extra_price', 0.0) or 0.0) if line.cutting_option_id else 0.0
            packaging_extra = sum(float(getattr(p, 'extra_price', 0.0) or 0.0) for p in line.packaging_ids)
            options_extra_unit = cutting_extra + packaging_extra
            base = line.price_unit * line.quantity
            line.discount_amount = base * (line.discount_percent / 100.0)
            line.price_subtotal = (base - line.discount_amount) + (options_extra_unit * line.quantity)
            line.tax_amount = line.price_subtotal * (line.tax_percent / 100.0)
            line.line_total = line.price_subtotal + line.tax_amount

    # --- ORM Overrides ---
    @api.constrains('quantity')
    def _check_quantity(self):
        for line in self:
            if line.quantity <= 0:
                raise ValidationError(
                    _("Quantity must be greater than zero.")
                )

    # --- Business Methods ---
    @staticmethod
    def _build_product_image_url(product):
        """Build the image URL for a product, checking main_image first then gallery."""
        try:
            from odoo.http import request
            base_url = request.httprequest.host_url.rstrip('/')
        except Exception:
            base_url = ''

        if getattr(product, 'main_image', False):
            return f"{base_url}/api/v1/image/jabin.product/{product.id}/main_image"
        first_img = product.product_image_ids[:1] if hasattr(product, 'product_image_ids') else None
        if first_img:
            return f"{base_url}/api/v1/image/jabin.product.image/{first_img.id}/image"
        return None

    def get_summary_line(self):
        """Get line summary as a dictionary."""
        self.ensure_one()
        cutting_extra = float(getattr(self.cutting_option_id, 'extra_price', 0.0) or 0.0) if self.cutting_option_id else 0.0
        packaging_extra = sum(float(getattr(p, 'extra_price', 0.0) or 0.0) for p in self.packaging_ids)
        discounted_base_unit = round(self.price_unit * (1.0 - (self.discount_percent / 100.0)), 2)
        effective_unit_price = round(discounted_base_unit + cutting_extra + packaging_extra, 2)

        name_ar = self.product_id.with_context(lang='ar_001').name or self.product_id.display_name
        name_en = self.product_id.with_context(lang='en_US').name or self.product_id.display_name
        req_lang = 'ar'
        try:
            from odoo.http import request as http_req
            accept_lang = (http_req.httprequest.headers.get('Accept-Language') or '').lower()
            if accept_lang.startswith('en'):
                req_lang = 'en'
        except Exception:
            pass
        localized_name = name_en if req_lang == 'en' else name_ar

        return {
            'id': self.id,
            'product_id': self.product_id.id,
            'product_name': localized_name,
            'product_name_ar': name_ar,
            'product_name_en': name_en,
            'product_image_url': self._build_product_image_url(self.product_id),
            'quantity': self.quantity,
            'base_price_unit': discounted_base_unit,
            'price_unit': effective_unit_price,
            'cutting_price': cutting_extra,
            'packaging_price': packaging_extra,
            'options_extra_unit': round(cutting_extra + packaging_extra, 2),
            'discount_percent': self.discount_percent,
            'tax_percent': self.tax_percent,
            'price_subtotal': self.price_subtotal,
            'discount_amount': self.discount_amount,
            'tax_amount': self.tax_amount,
            'line_total': self.line_total,
            'cutting_option': {
                'id': self.cutting_option_id.id,
                'name': self.cutting_option_id.name,
                'extra_price': cutting_extra,
            } if self.cutting_option_id else None,
            'packaging_options': [
                {
                    'id': p.id,
                    'name': p.name,
                    'extra_price': float(getattr(p, 'extra_price', 0.0) or 0.0),
                }
                for p in self.packaging_ids
            ],
            'excluded_parts': [{'id': p.id, 'name': p.name, 'extra_price': 0.0} for p in self.excluded_part_ids],
            'size_id': self.size_id.id if self.size_id else None,
            'size_name': self.size_id.name if self.size_id else None,
            'size_price': discounted_base_unit if self.size_id else None,
            'size': {
                'id': self.size_id.id,
                'name': self.size_id.name,
                'sub_title': self.size_id.sub_title or '',
                'price': discounted_base_unit,
                'calories': self.size_id.calories,
                'loyalty_points': self.size_id.loyalty_points,
                'active': self.size_id.active,
            } if self.size_id else None,
            'notes': self.notes or None,
        }

    def get_summary_lines(self):
        """Get summary for all lines."""
        return [line.get_summary_line() for line in self]