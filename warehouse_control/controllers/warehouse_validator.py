# -*- coding: utf-8 -*-
# Copyright (c) 2024, Your Company and contributors
# For license information, please see license.txt

import frappe
from frappe import _

# =============================================================================
# WAREHOUSE LIST CACHE
# =============================================================================
# _calculate_allowed_warehouses() needs the full list of active warehouses
# (name/building/category) to work out what a user is allowed to touch. On a
# site with a large warehouse count, querying frappe.get_all("Warehouse", ...)
# fresh on every single before_save/before_submit — for Stock Entry, Purchase
# Receipt, Purchase Invoice, Sales Invoice, Delivery Note, Subcontracting
# Receipt, Stock Reconciliation, and Material Request, for every user, every
# time — is a full-table read that gets paid for over and over even though
# the underlying data (which warehouses exist, their building/category)
# rarely changes within a short window. Caching it in Redis removes that
# duplicated cost from the hot save/submit path.
_WAREHOUSE_CACHE_KEY = "warehouse_control:all_active_warehouses"
_WAREHOUSE_CACHE_TTL_SECONDS = 300  # 5 minutes; also invalidated eagerly below


def _get_all_active_warehouses():
    """
    Return active warehouses as a list of {name, building, warehouse_category}
    dicts, served from cache when available. Falls back to a direct DB read
    on a cache miss (first call after TTL expiry, cache flush, or invalidation).
    """
    cached = frappe.cache().get_value(_WAREHOUSE_CACHE_KEY)
    if cached is not None:
        return cached

    warehouses = frappe.get_all(
        "Warehouse",
        fields=["name", "building", "warehouse_category"],
        filters={"disabled": 0},
    )
    frappe.cache().set_value(
        _WAREHOUSE_CACHE_KEY, warehouses, expires_in_sec=_WAREHOUSE_CACHE_TTL_SECONDS
    )
    return warehouses


def clear_warehouse_cache(doc=None, method=None):
    """
    Invalidate the cached warehouse list. Bound to Warehouse doc_events
    (after_insert / on_update / on_trash) in hooks.py so that creating,
    disabling, renaming a building on, or deleting a warehouse is reflected
    immediately for the next save/submit, rather than waiting up to
    _WAREHOUSE_CACHE_TTL_SECONDS for the cache to expire on its own.

    The doc_events run before the Warehouse save is committed. If another
    user saves a document in that gap, the list is rebuilt from the old,
    still-committed data and stays stale for the full TTL, so it has to be
    cleared again once the commit has gone through.
    """
    _delete_warehouse_cache()
    frappe.db.after_commit.add(_delete_warehouse_cache)


def _delete_warehouse_cache():
    frappe.cache().delete_value(_WAREHOUSE_CACHE_KEY)


def validate_warehouse_access(doc, method=None):
    """
    Main entry point for warehouse validation
    Validates warehouse access based on user's assigned building
    
    This function is called from hooks for various stock documents before save/submit
    """
    # ✅ CHECK IF APP IS ENABLED - If disabled, skip all validation
    try:
        if frappe.db.exists("Warehouse Control Settings", "Warehouse Control Settings"):
            enabled = frappe.db.get_value("Warehouse Control Settings", 
                "Warehouse Control Settings", "enable_app")
            
            # Robust check - handle 0, "0", None, False
            if not enabled or enabled == 0 or enabled == "0":
                # App is disabled - skip validation entirely
                return
    except Exception as e:
        # If settings don't exist or error occurs, continue with validation for safety
        frappe.log_error(f"Error checking Warehouse Control settings: {str(e)}")
        pass
    
    # Check if user should be exempted from validation
    if should_skip_validation():
        return

    # ✅ CHEAP DOCTYPE-SPECIFIC EARLY EXIT — do this BEFORE constructing
    # WarehouseAccessValidator. The constructor loads and iterates every
    # Warehouse record (frappe.get_all("Warehouse", ...)) regardless of
    # whether this particular document will end up needing any warehouse
    # checks at all. For doctypes/flags where we already know up front
    # that there's nothing to validate (e.g. a Purchase/Sales Invoice with
    # update_stock unchecked, or a Material Request that isn't a
    # "Material Transfer"), skip building the validator entirely so we
    # don't pay for a full warehouse scan on every single save/submit of
    # documents that never touch a warehouse.
    if not _document_needs_warehouse_validation(doc):
        return

    # Perform warehouse validation
    validator = WarehouseAccessValidator(frappe.session.user)
    validator.validate_document(doc)


def _document_needs_warehouse_validation(doc):
    """
    Lightweight, field-only check (no DB queries) that mirrors the
    doctype-specific early-exit conditions inside
    WarehouseAccessValidator.validate_document(), so we can bail out
    before paying the cost of constructing the validator (which loads
    every Warehouse record) for documents that don't need any warehouse
    checks in the first place.

    This must stay in sync with the per-doctype methods on
    WarehouseAccessValidator (_validate_purchase_invoice,
    _validate_sales_invoice, _validate_material_request). It's
    intentionally conservative: doctypes not listed here always return
    True so validation still runs for them (e.g. Stock Entry, Purchase
    Receipt, Delivery Note, Subcontracting Receipt, Stock Reconciliation
    always have warehouse fields to check).
    """
    doctype = doc.doctype

    # Purchase Invoice / Sales Invoice only touch warehouses when
    # update_stock is enabled — otherwise there's no stock movement at
    # all (e.g. a plain Expense Invoice) and nothing to validate.
    if doctype in ("Purchase Invoice", "Sales Invoice"):
        return bool(doc.update_stock)

    # Material Request only has warehouse fields relevant to this
    # validator when it's a "Material Transfer" request.
    if doctype == "Material Request":
        return doc.material_request_type == "Material Transfer"

    return True


def should_skip_validation():
    """Check if current user should skip warehouse validation"""
    user = frappe.session.user
    
    # Skip for privileged users who can access all warehouses
    privileged_roles = ['System Manager', 'Stock Manager', 'Administrator']
    user_roles = frappe.get_roles(user)
    
    if any(role in user_roles for role in privileged_roles):
        return True
    
    # Skip for automated processes
    if user in ['Administrator', 'Guest']:
        return True
    
    return False


class WarehouseAccessValidator:
    """
    Validates warehouse access based on user's assigned building
    
    Business Rules:
    - Users can only SOURCE stock from their own building's warehouses + subcontractor warehouses
    - Users can TARGET stock to their own building's warehouses + ALL In Transit warehouses + subcontractor warehouses
    - Subcontractor warehouses are accessible by all users (both SOURCE and TARGET)
    - Warehouses starting with "SUB - " or "Direct Delivery" are universally accessible
    - Privileged roles (System Manager, Stock Manager) bypass all restrictions
    
    Special Rules for "Send to Subcontractor":
    - Allow: "Direct Delivery%" → "SUB - %"
    - Block: "SUB - %" → "SUB - %" (no subcontractor-to-subcontractor)
    - Block: "Direct Delivery%" → "Direct Delivery%" (no direct delivery-to-direct delivery)

    Special Rules for "Material Transfer" involving SUB - * / DIRECT DELIVERY warehouses:
    - Allow: "SUB - %" or "DIRECT DELIVERY%" → own building warehouse (return flow)
    - Block: "SUB - %" → "SUB - %"
    - Block: "DIRECT DELIVERY%" → "DIRECT DELIVERY%"
    - Block: "SUB - %" → "DIRECT DELIVERY%" (reverse flow)
    """
    
    def __init__(self, user):
        self.user = user
        self.user_building = None
        self.allowed_source_warehouses = set()
        self.allowed_target_warehouses = set()
        self._load_user_permissions()
    
    def _load_user_permissions(self):
        """Load user's building and calculate allowed warehouses"""
        # Get user's assigned building
        self.user_building = frappe.db.get_value("User", self.user, "assigned_building")
        
        if not self.user_building:
            # User has no building assigned - no warehouse access
            return
        
        # Calculate allowed warehouses
        self._calculate_allowed_warehouses()
    
    def _calculate_allowed_warehouses(self):
        """Calculate which warehouses user can access as SOURCE and TARGET"""
        if not self.user_building:
            return
        
        # Get all warehouses (cached — see _get_all_active_warehouses above)
        all_warehouses = _get_all_active_warehouses()
        
        for wh in all_warehouses:
            warehouse_name = wh["name"]
            warehouse_building = wh["building"]
            warehouse_category = wh["warehouse_category"]
            
            # Subcontractor warehouses - accessible by everyone (SOURCE and TARGET)
            if warehouse_category == "Subcontractor":
                self.allowed_source_warehouses.add(warehouse_name)
                self.allowed_target_warehouses.add(warehouse_name)
                continue
            
            # Own building's warehouses - accessible as both SOURCE and TARGET
            if warehouse_building == self.user_building:
                self.allowed_source_warehouses.add(warehouse_name)
                self.allowed_target_warehouses.add(warehouse_name)
                continue
            
            # In Transit warehouses from OTHER buildings
            # Can ONLY be used as TARGET (not SOURCE)
            if warehouse_category == "In Transit":
                self.allowed_target_warehouses.add(warehouse_name)
                # Explicitly NOT added to source warehouses
    
    def _get_allowed_source_warehouses(self):
        """Get set of warehouses user can use as SOURCE"""
        return self.allowed_source_warehouses
    
    def _get_allowed_target_warehouses(self):
        """Get set of warehouses user can use as TARGET"""
        return self.allowed_target_warehouses
    
    def _is_universally_accessible_warehouse(self, warehouse):
        """
        Check if warehouse is universally accessible by naming pattern
        
        Warehouses starting with "SUB - " or "Direct Delivery" (case-insensitive) are accessible by all users
        
        Supports:
        - "SUB - ABC" or "sub - abc" or "Sub - ABC"
        - "Direct Delivery - XYZ" or "DIRECT DELIVERY - XYZ" or "direct delivery - xyz"
        """
        if not warehouse:
            return False
        
        # Convert to uppercase for case-insensitive comparison
        warehouse_upper = warehouse.upper()
        
        # Check if starts with "SUB - " or "DIRECT DELIVERY" (case-insensitive)
        return warehouse_upper.startswith("SUB - ") or warehouse_upper.startswith("DIRECT DELIVERY")
    
    def validate_warehouse(self, warehouse, warehouse_type, row_idx=None, doc_name=None, skip_naming_check=False):
        """
        Validate a single warehouse
        
        Args:
            warehouse: Warehouse name to validate
            warehouse_type: Either 'source' or 'target'
            row_idx: Row number in child table (for error messages)
            doc_name: Document name (for error messages)
            skip_naming_check: If True, skip universal warehouse naming check (used for special validations)
        """
        if not warehouse:
            return  # Empty warehouse is handled by mandatory field validation
        
        if not self.user_building:
            frappe.throw(_(
                "You do not have a building assigned. "
                "Please contact your System Manager to assign you to a building."
            ))
        
        # Check if warehouse is universally accessible by naming pattern (unless explicitly skipped)
        if not skip_naming_check and self._is_universally_accessible_warehouse(warehouse):
            # Warehouse starts with "SUB - " or "Direct Delivery" - allow access
            return
        
        # Determine which set of allowed warehouses to check
        if warehouse_type == 'source':
            allowed_warehouses = self._get_allowed_source_warehouses()
        else:  # target
            allowed_warehouses = self._get_allowed_target_warehouses()
        
        # Check if warehouse is allowed
        if warehouse not in allowed_warehouses:
            # Get warehouse details for better error message
            wh_details = frappe.db.get_value("Warehouse", warehouse, 
                ["building", "warehouse_category"], as_dict=True)
            
            wh_building = wh_details.building if wh_details else "Unknown"
            wh_category = wh_details.warehouse_category if wh_details else "Regular"
            
            # Build error message
            row_info = f"Row #{row_idx}: " if row_idx else ""
            
            # Special message for In Transit warehouses from other buildings used as SOURCE
            if wh_category == "In Transit" and wh_building != self.user_building and warehouse_type == 'source':
                frappe.throw(_(
                    "{row_info}You cannot use In Transit warehouse <b>{warehouse}</b> from Building <b>{wh_building}</b> as SOURCE. "
                    "In Transit warehouses from other buildings can only be used as TARGET.<br><br>"
                    "Your assigned building is <b>{user_building}</b>."
                ).format(
                    row_info=row_info,
                    warehouse=warehouse,
                    wh_building=wh_building,
                    user_building=self.user_building
                ))
            
            # General access denied message
            frappe.throw(_(
                "{row_info}You do not have access to use warehouse <b>{warehouse}</b> as {warehouse_type}.<br>"
                "Warehouse Building: <b>{wh_building}</b><br>"
                "Warehouse Category: <b>{wh_category}</b><br><br>"
                "Your assigned building is <b>{user_building}</b>.<br><br>"
                "You can only {action} from: {allowed_list}"
            ).format(
                row_info=row_info,
                warehouse=warehouse,
                warehouse_type=warehouse_type.upper(),
                wh_building=wh_building or "Not Assigned",
                wh_category=wh_category or "Regular",
                user_building=self.user_building,
                action="source stock" if warehouse_type == 'source' else "send stock to",
                allowed_list=", ".join(sorted(list(allowed_warehouses)[:5])) + 
                    (f" and {len(allowed_warehouses) - 5} more" if len(allowed_warehouses) > 5 else "")
            ))
    
    def _get_warehouse_category(self, warehouse):
        """Get warehouse_category for a warehouse, with per-instance caching."""
        if not hasattr(self, '_warehouse_category_cache'):
            self._warehouse_category_cache = {}

        if warehouse not in self._warehouse_category_cache:
            self._warehouse_category_cache[warehouse] = frappe.db.get_value(
                "Warehouse", warehouse, "warehouse_category"
            )

        return self._warehouse_category_cache[warehouse]

    def _validate_no_in_transit_to_in_transit(self, source_warehouse, target_warehouse, row_idx):
        """
        Hard rule: an In Transit warehouse can never be the source AND target of the
        same transfer at once, regardless of which buildings the two warehouses
        belong to and regardless of Stock Entry purpose.

        This is checked before any purpose-specific or building-based logic, because
        without it an In Transit warehouse that happens to sit in the user's own
        assigned building is treated as a normal own-building warehouse (allowed as
        both SOURCE and TARGET) and slips through even though the other side is also
        In Transit.
        """
        if not source_warehouse or not target_warehouse:
            return

        source_category = self._get_warehouse_category(source_warehouse)
        target_category = self._get_warehouse_category(target_warehouse)

        if source_category == "In Transit" and target_category == "In Transit":
            frappe.throw(_(
                "Row #{row_idx}: In-Transit warehouse to In-Transit warehouse transfers "
                "are not allowed.<br><br>"
                "Source: <b>{source}</b> (In Transit)<br>"
                "Target: <b>{target}</b> (In Transit)<br><br>"
                "Stock must be received into a non-transit warehouse before it can be "
                "moved onward."
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

    def _validate_no_subcontractor_pattern_to_same_pattern(self, source_warehouse, target_warehouse, row_idx):
        """
        Hard rule, purpose-agnostic: SUB - * and DIRECT DELIVERY * warehouses are
        "Subcontractor" category, which means the building-vs-category logic in
        _calculate_allowed_warehouses() adds them to BOTH allowed_source_warehouses
        and allowed_target_warehouses for every user, regardless of which building
        they belong to. That's what makes them universally accessible for legitimate
        subcontractor flows — but it also means a same-pattern transfer (SUB -> SUB,
        or DIRECT DELIVERY -> DIRECT DELIVERY) would pass plain validate_warehouse()
        checks with no purpose-specific handling in the way.

        This mirrors _validate_no_in_transit_to_in_transit(): it runs before any
        purpose branching so it can't be skipped just because the Stock Entry uses a
        purpose other than "Send to Subcontractor" or "Material Transfer".
        """
        if not source_warehouse or not target_warehouse:
            return

        source_upper = source_warehouse.upper()
        target_upper = target_warehouse.upper()

        source_is_dd = source_upper.startswith("DIRECT DELIVERY")
        source_is_sub = source_upper.startswith("SUB - ")
        target_is_dd = target_upper.startswith("DIRECT DELIVERY")
        target_is_sub = target_upper.startswith("SUB - ")

        if source_is_sub and target_is_sub:
            frappe.throw(_(
                "Row #{row_idx}: Subcontractor-to-Subcontractor transfers are not allowed.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b><br><br>"
                "You cannot transfer stock from one subcontractor warehouse to another "
                "subcontractor warehouse."
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

        if source_is_dd and target_is_dd:
            frappe.throw(_(
                "Row #{row_idx}: Direct Delivery-to-Direct Delivery transfers are not allowed.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b><br><br>"
                "You cannot transfer stock from one Direct Delivery warehouse to another "
                "Direct Delivery warehouse."
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

    def _validate_send_to_subcontractor_naming(self, source_warehouse, target_warehouse, row_idx):
        """
        Special validation for "Send to Subcontractor" warehouse naming patterns
        
        Rules:
        1. ✅ Allow: "Direct Delivery%" → "SUB - %"
        2. ❌ Block: "SUB - %" → "SUB - %" (no subcontractor-to-subcontractor)
        3. ❌ Block: "Direct Delivery%" → "Direct Delivery%" (no direct delivery-to-direct delivery)
        """
        if not source_warehouse or not target_warehouse:
            return
        
        source_is_direct_delivery = source_warehouse.upper().startswith("DIRECT DELIVERY")
        source_is_sub = source_warehouse.upper().startswith("SUB - ")
        target_is_direct_delivery = target_warehouse.upper().startswith("DIRECT DELIVERY")
        target_is_sub = target_warehouse.upper().startswith("SUB - ")
        
        # Rule 1: Block SUB → SUB transfers
        if source_is_sub and target_is_sub:
            frappe.throw(_(
                "Row #{row_idx}: Subcontractor-to-Subcontractor transfers are not allowed.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b><br><br>"
                "You cannot transfer stock from one subcontractor warehouse to another subcontractor warehouse."
            ).format(
                row_idx=row_idx,
                source=source_warehouse,
                target=target_warehouse
            ))
        
        # Rule 2: Block Direct Delivery → Direct Delivery transfers
        if source_is_direct_delivery and target_is_direct_delivery:
            frappe.throw(_(
                "Row #{row_idx}: Direct Delivery-to-Direct Delivery transfers are not allowed.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b><br><br>"
                "You cannot transfer stock from one Direct Delivery warehouse to another Direct Delivery warehouse."
            ).format(
                row_idx=row_idx,
                source=source_warehouse,
                target=target_warehouse
            ))
        
        # Rule 3: Allow Direct Delivery → SUB (this is the intended flow)
        if source_is_direct_delivery and target_is_sub:
            # This is allowed - no error
            pass

    def _validate_material_transfer_naming(self, source_warehouse, target_warehouse, row_idx):
        """
        Special validation for "Material Transfer" when either warehouse is a
        SUB - * or DIRECT DELIVERY * warehouse.

        Called only when at least one side matches the universal naming pattern,
        so the normal naming bypass is intentionally skipped for this purpose.

        Rules:
        1. ✅ Allow: "SUB - %" or "DIRECT DELIVERY%" → own building warehouse (return flow)
        2. ❌ Block: "SUB - %" → "SUB - %"
        3. ❌ Block: "DIRECT DELIVERY%" → "DIRECT DELIVERY%"
        4. ❌ Block: "SUB - %" → "DIRECT DELIVERY%" (reverse flow — use Send to Subcontractor instead)
        """
        if not source_warehouse or not target_warehouse:
            return

        source_upper = source_warehouse.upper()
        target_upper = target_warehouse.upper()

        source_is_sub = source_upper.startswith("SUB - ")
        source_is_dd  = source_upper.startswith("DIRECT DELIVERY")
        target_is_sub = target_upper.startswith("SUB - ")
        target_is_dd  = target_upper.startswith("DIRECT DELIVERY")

        # Rule 2: Block SUB → SUB
        if source_is_sub and target_is_sub:
            frappe.throw(_(
                "Row #{row_idx}: Subcontractor-to-Subcontractor transfers are not allowed "
                "in Material Transfer.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b>"
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

        # Rule 3: Block DIRECT DELIVERY → DIRECT DELIVERY
        if source_is_dd and target_is_dd:
            frappe.throw(_(
                "Row #{row_idx}: Direct Delivery-to-Direct Delivery transfers are not allowed "
                "in Material Transfer.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b>"
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

        # Rule 4: Block SUB → DIRECT DELIVERY (reverse flow)
        if source_is_sub and target_is_dd:
            frappe.throw(_(
                "Row #{row_idx}: Transferring from a Subcontractor warehouse to a Direct Delivery "
                "warehouse is not allowed in Material Transfer.<br><br>"
                "Source: <b>{source}</b><br>"
                "Target: <b>{target}</b><br><br>"
                "To send stock to a subcontractor, use <b>Send to Subcontractor</b> purpose instead."
            ).format(row_idx=row_idx, source=source_warehouse, target=target_warehouse))

        # Rule 1: Allow SUB/DD → own building warehouse — no error, falls through to
        # the normal validate_warehouse() call in _validate_stock_entry() which will
        # confirm the target is actually in the user's building.

    def validate_document(self, doc):
        """
        Validate warehouse access for a document
        Routes to appropriate validator based on doctype
        """
        doctype = doc.doctype
        
        if doctype == "Stock Entry":
            self._validate_stock_entry(doc)
        elif doctype == "Purchase Receipt":
            self._validate_purchase_receipt(doc)
        elif doctype == "Purchase Invoice":
            self._validate_purchase_invoice(doc)
        elif doctype == "Sales Invoice":
            self._validate_sales_invoice(doc)
        elif doctype == "Delivery Note":
            self._validate_delivery_note(doc)
        elif doctype == "Subcontracting Receipt":
            self._validate_subcontracting_receipt(doc)
        elif doctype == "Stock Reconciliation":
            self._validate_stock_reconciliation(doc)
        elif doctype == "Material Request":
            self._validate_material_request(doc)
    
    def _validate_stock_entry(self, doc):
        """
        Validate Stock Entry - has both source and target warehouses
        
        Special handling for "Send to Subcontractor":
        - Validates naming patterns (Direct Delivery/SUB restrictions)
        - Then validates normal warehouse access

        Special handling for "Material Transfer":
        - When either warehouse is SUB - * or DIRECT DELIVERY *, the naming
          bypass is skipped and _validate_material_transfer_naming() is called
          first to enforce the allowed/blocked combinations.
        - The target must still resolve to the user's own building warehouse
          (validated via skip_naming_check=True).
        """
        # Hard rules, applies to every purpose — run before purpose-specific branches
        # below so building-based or naming-based allowances can't accidentally let
        # these through:
        #   - In Transit -> In Transit is never allowed
        #   - SUB -> SUB / DIRECT DELIVERY -> DIRECT DELIVERY is never allowed
        for idx, item in enumerate(doc.items, start=1):
            if item.s_warehouse and item.t_warehouse:
                self._validate_no_in_transit_to_in_transit(item.s_warehouse, item.t_warehouse, idx)
                self._validate_no_subcontractor_pattern_to_same_pattern(item.s_warehouse, item.t_warehouse, idx)

        # Special handling for "Send to Subcontractor"
        if doc.purpose == "Send to Subcontractor":
            for idx, item in enumerate(doc.items, start=1):
                # First, validate naming patterns for Send to Subcontractor
                if item.s_warehouse and item.t_warehouse:
                    self._validate_send_to_subcontractor_naming(
                        item.s_warehouse, 
                        item.t_warehouse, 
                        idx
                    )
                
                # Then validate normal warehouse access (source only for this purpose)
                if item.s_warehouse:
                    self.validate_warehouse(item.s_warehouse, 'source', idx, doc.name)
                
                # Also validate target warehouse access
                if item.t_warehouse:
                    self.validate_warehouse(item.t_warehouse, 'target', idx, doc.name)
            return

        # Special handling for "Material Transfer"
        if doc.purpose == "Material Transfer":
            for idx, item in enumerate(doc.items, start=1):
                s_wh = item.s_warehouse
                t_wh = item.t_warehouse

                s_is_special = self._is_universally_accessible_warehouse(s_wh)
                t_is_special = self._is_universally_accessible_warehouse(t_wh)

                if s_is_special or t_is_special:
                    # At least one side is SUB - * or DIRECT DELIVERY *
                    # Run the naming-pattern block rules first
                    if s_wh and t_wh:
                        self._validate_material_transfer_naming(s_wh, t_wh, idx)

                    # Source: if it is a special warehouse, validate with skip_naming_check
                    # so the building/category check is enforced (not bypassed)
                    if s_wh:
                        self.validate_warehouse(
                            s_wh, 'source', idx, doc.name,
                            skip_naming_check=s_is_special
                        )

                    # Target: same — skip naming bypass so building check runs
                    if t_wh:
                        self.validate_warehouse(
                            t_wh, 'target', idx, doc.name,
                            skip_naming_check=t_is_special
                        )
                else:
                    # Neither side is a special warehouse — normal validation
                    if s_wh:
                        self.validate_warehouse(s_wh, 'source', idx, doc.name)
                    if t_wh:
                        self.validate_warehouse(t_wh, 'target', idx, doc.name)
            return
        
        # All other Stock Entry purposes — validate both source and target normally
        for idx, item in enumerate(doc.items, start=1):
            if item.s_warehouse:
                self.validate_warehouse(item.s_warehouse, 'source', idx, doc.name)
            if item.t_warehouse:
                self.validate_warehouse(item.t_warehouse, 'target', idx, doc.name)
    
    def _validate_purchase_receipt(self, doc):
        """
        Validate Purchase Receipt
        - Regular: warehouse is TARGET (receiving stock from supplier)
        - Return: warehouse is SOURCE (sending stock back to supplier)
        
        Special: Warehouses starting with "SUB - " or "Direct Delivery" are universally accessible
        """
        is_return = getattr(doc, 'is_return', 0)
        warehouse_type = 'source' if is_return else 'target'
        
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                # Naming pattern check is done inside validate_warehouse
                self.validate_warehouse(item.warehouse, warehouse_type, idx, doc.name)
            if item.rejected_warehouse:
                # Naming pattern check is done inside validate_warehouse
                self.validate_warehouse(item.rejected_warehouse, warehouse_type, idx, doc.name)
    
    def _validate_purchase_invoice(self, doc):
        """
        Validate Purchase Invoice
        - Regular: warehouse is TARGET (if update_stock is enabled)
        - Return: warehouse is SOURCE (sending stock back to supplier)
        """
        if not doc.update_stock:
            return  # No stock impact, skip validation
        
        is_return = getattr(doc, 'is_return', 0)
        warehouse_type = 'source' if is_return else 'target'
        
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                self.validate_warehouse(item.warehouse, warehouse_type, idx, doc.name)
    
    def _validate_sales_invoice(self, doc):
        """
        Validate Sales Invoice
        - Regular: warehouse is SOURCE (if update_stock is enabled)
        - Return: warehouse is TARGET (receiving stock back from customer)
        """
        if not doc.update_stock:
            return  # No stock impact, skip validation
        
        is_return = getattr(doc, 'is_return', 0)
        warehouse_type = 'target' if is_return else 'source'
        
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                self.validate_warehouse(item.warehouse, warehouse_type, idx, doc.name)
    
    def _validate_delivery_note(self, doc):
        """
        Validate Delivery Note
        - Regular: warehouse is SOURCE (issuing stock to customer)
        - Return: warehouse is TARGET (receiving stock back from customer)
        """
        is_return = getattr(doc, 'is_return', 0)
        warehouse_type = 'target' if is_return else 'source'
        
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                self.validate_warehouse(item.warehouse, warehouse_type, idx, doc.name)
    
    def _validate_subcontracting_receipt(self, doc):
        """
        Validate Subcontracting Receipt
        - warehouse is TARGET (receiving finished goods)
        - rejected_warehouse is TARGET
        - reserve_warehouse is SOURCE (for supplied items)
        
        Special: Warehouses starting with "SUB - " or "Direct Delivery" are universally accessible
        """
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                # Naming pattern check is done inside validate_warehouse
                self.validate_warehouse(item.warehouse, 'target', idx, doc.name)
            if item.rejected_warehouse:
                # Naming pattern check is done inside validate_warehouse
                self.validate_warehouse(item.rejected_warehouse, 'target', idx, doc.name)
        
        # Validate supplied items (reserve warehouse is SOURCE)
        for idx, supplied_item in enumerate(doc.supplied_items, start=1):
            if hasattr(supplied_item, 'reserve_warehouse') and supplied_item.reserve_warehouse:
                self.validate_warehouse(supplied_item.reserve_warehouse, 'source', idx, doc.name)
    
    def _validate_stock_reconciliation(self, doc):
        """Validate Stock Reconciliation - warehouse is TARGET (can increase/decrease)"""
        for idx, item in enumerate(doc.items, start=1):
            if item.warehouse:
                self.validate_warehouse(item.warehouse, 'target', idx, doc.name)
    
    def _validate_material_request(self, doc):
        """Validate Material Request - only Material Transfer type has warehouses"""
        if doc.material_request_type != "Material Transfer":
            return  # Only validate Material Transfer type
        
        for idx, item in enumerate(doc.items, start=1):
            if item.from_warehouse:
                self.validate_warehouse(item.from_warehouse, 'source', idx, doc.name)
            if item.warehouse:
                self.validate_warehouse(item.warehouse, 'target', idx, doc.name)