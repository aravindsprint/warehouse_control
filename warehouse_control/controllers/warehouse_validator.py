# -*- coding: utf-8 -*-
# Copyright (c) 2024, Your Company and contributors
# For license information, please see license.txt

import frappe
from frappe import _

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
    
    # Perform warehouse validation
    validator = WarehouseAccessValidator(frappe.session.user)
    validator.validate_document(doc)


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
        # Per-instance cache of {warehouse_name: {"building": ..., "warehouse_category": ...}}
        # Populated lazily, one row per *distinct* warehouse actually referenced by the
        # document being validated - never a full-table scan. See _get_warehouse_info().
        self._warehouse_info_cache = {}
        self._load_user_permissions()
    
    def _load_user_permissions(self):
        """Load user's assigned building. No warehouse data is fetched here -
        warehouses are looked up on demand, one at a time, only for the specific
        warehouses referenced by the document being validated (see
        _get_warehouse_info / validate_warehouse). Fetching and iterating over
        every Warehouse record here was the cause of severe save-time slowdowns
        on sites with thousands of warehouses."""
        self.user_building = frappe.db.get_value("User", self.user, "assigned_building")

    def _get_warehouse_info(self, warehouse):
        """Get {"building": ..., "warehouse_category": ...} for a single warehouse,
        with per-instance caching so the same warehouse is never queried twice
        during one document's validation."""
        if not warehouse:
            return {"building": None, "warehouse_category": None}

        if warehouse not in self._warehouse_info_cache:
            info = frappe.db.get_value(
                "Warehouse", warehouse, ["building", "warehouse_category"], as_dict=True
            ) or {}
            self._warehouse_info_cache[warehouse] = {
                "building": info.get("building"),
                "warehouse_category": info.get("warehouse_category"),
            }

        return self._warehouse_info_cache[warehouse]

    def _is_warehouse_allowed(self, warehouse, warehouse_type):
        """
        Decide, for a single warehouse, whether the current user may use it as the
        given warehouse_type ('source' or 'target') - without ever loading the full
        Warehouse table. Mirrors the business rules previously encoded via the
        allowed_source_warehouses / allowed_target_warehouses sets:

        - Subcontractor category -> allowed as both SOURCE and TARGET
        - Warehouse's own building matches the user's building -> allowed as both
        - In Transit category from another building -> allowed as TARGET only
        - Anything else -> not allowed
        """
        info = self._get_warehouse_info(warehouse)
        wh_building = info.get("building")
        wh_category = info.get("warehouse_category")

        if wh_category == "Subcontractor":
            return True

        if wh_building == self.user_building:
            return True

        if wh_category == "In Transit" and warehouse_type == "target":
            return True

        return False
    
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
        
        # Check if warehouse is allowed - looked up per-warehouse (cached), never by
        # scanning/precomputing the full warehouse table.
        if not self._is_warehouse_allowed(warehouse, warehouse_type):
            # Get warehouse details for better error message (already cached above)
            wh_details = self._get_warehouse_info(warehouse)
            
            wh_building = wh_details.get("building") or "Unknown"
            wh_category = wh_details.get("warehouse_category") or "Regular"
            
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
            
            # General access denied message. The "allowed_list" sample below is fetched
            # with a single targeted, limited query - only on this (rare) error path -
            # instead of the old approach of pre-loading every warehouse in the system
            # up front on every document save just in case an error needed to list a
            # few examples.
            allowed_list = self._get_sample_allowed_warehouses(warehouse_type)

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
                allowed_list=allowed_list
            ))

    def _get_sample_allowed_warehouses(self, warehouse_type, limit=5):
        """Build a short 'e.g. these warehouses' sample string for the error message,
        via one small, indexed, limited query - not by scanning the whole table.
        Only ever called right before frappe.throw(), i.e. on the rare invalid-save
        path, so its cost never affects normal saves."""
        or_filters = [["building", "=", self.user_building]]
        or_filters.append(["warehouse_category", "=", "Subcontractor"])
        if warehouse_type == "target":
            or_filters.append(["warehouse_category", "=", "In Transit"])

        matches = frappe.get_all(
            "Warehouse",
            fields=["name"],
            filters={"disabled": 0},
            or_filters=or_filters,
            order_by="name",
            limit_page_length=limit + 1,
        )
        names = sorted(w.name for w in matches[:limit])
        if len(matches) > limit:
            # We only fetched limit+1 rows, so we don't know the true total count -
            # get it with a cheap COUNT(*) using the same filters instead of another
            # full fetch.
            total = frappe.db.count(
                "Warehouse",
                filters={"disabled": 0},
                or_filters=or_filters,
            )
            return ", ".join(names) + f" and {max(total - limit, 0)} more"
        return ", ".join(names)
    
    def _get_warehouse_category(self, warehouse):
        """Get warehouse_category for a warehouse. Backed by the same per-warehouse
        cache as _get_warehouse_info(), so looking up category and building for the
        same warehouse only ever costs one query."""
        return self._get_warehouse_info(warehouse).get("warehouse_category")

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