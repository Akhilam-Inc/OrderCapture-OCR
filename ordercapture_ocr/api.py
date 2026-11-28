import io
import json
from re import sub

import frappe
import pandas as pd
import PyPDF2
from erpnext.stock.get_item_details import get_item_details as original_get_item_details
from frappe import _
from frappe.utils import cstr

from ordercapture_ocr.ordercapture_ocr.ocr_processor.pdf_to_table import (
    pdf_tables_to_json,
)
from ordercapture_ocr.ordercapture_ocr.ocr_processor.structure_data_with_llm import (
    parse_purchase_order_with_llm,
)


@frappe.whitelist()
def get_ocr_documents(
    date=None, limit=10, offset=0, search="", file_type="all", status="all"
):
    """
    Get OCR Document Processor list for the dashboard with server-side pagination.
    Returns documents for the given date (default: today) with pagination, search, and filter.

    Args:
        date: Filter by date (default: today)
        limit: Page size (default: 10)
        offset: Number of records to skip (default: 0)
        search: Search in file_path, name, and sales_order (optional)
        file_type: Filter by file type - all, pdf, excel, csv (default: all)
        status: Filter by status - all, Pending, Failed, Processed, Completed (default: all)

    Returns:
        dict: { "data": [...], "total": N }
    """
    from frappe.query_builder import DocType
    from frappe.query_builder.functions import Count
    from frappe.utils import today

    if not date:
        date = today()

    limit = int(limit)
    offset = int(offset)
    search = (search or "").strip()
    file_type = (file_type or "all").lower() if file_type else "all"
    status = (status or "all").strip() if status else "all"

    ocr_doc = DocType("OCR Document Processor")

    # Build data query
    data_query = (
        frappe.qb.from_(ocr_doc)
        .select(
            ocr_doc.name.as_("id"),
            ocr_doc.creation.as_("date"),
            ocr_doc.file_path,
            ocr_doc.sales_order.as_("sales"),
            ocr_doc.request_header.as_("processed"),
            ocr_doc.status,
            ocr_doc.customer,
        )
        .where(ocr_doc.date == date)
        .orderby(ocr_doc.creation, order=frappe.qb.desc)
        .limit(limit)
        .offset(offset)
    )

    # Build count query
    count_query = (
        frappe.qb.from_(ocr_doc)
        .select(Count(ocr_doc.name))
        .where(ocr_doc.date == date)
    )

    search_term = f"%{search}%" if search else None

    def apply_filters(q):
        if search_term:
            q = q.where(
                (ocr_doc.file_path.like(search_term))
                | (ocr_doc.name.like(search_term))
                | (ocr_doc.sales_order.like(search_term))
            )
        if file_type == "pdf":
            q = q.where(ocr_doc.file_path.like("%.pdf"))
        elif file_type == "excel":
            q = q.where(
                (ocr_doc.file_path.like("%.xlsx")) | (ocr_doc.file_path.like("%.xls"))
            )
        elif file_type == "csv":
            q = q.where(ocr_doc.file_path.like("%.csv"))
        if status and status != "all":
            q = q.where(ocr_doc.status == status)
        return q

    data_query = apply_filters(data_query)
    count_query = apply_filters(count_query)

    docs = data_query.run(as_dict=True)
    total = count_query.run()[0][0]

    return {"data": docs, "total": total}


@frappe.whitelist()
def delete_all_ocr_documents_for_date(date=None):
    """Delete all OCR Document Processor documents for the given date (default: today)."""
    from frappe.utils import today

    if not date:
        date = today()

    names = frappe.get_all(
        "OCR Document Processor",
        filters={"date": date},
        pluck="name",
    )
    for name in names:
        frappe.delete_doc("OCR Document Processor", name)
    frappe.db.commit()
    return {"deleted": len(names)}


@frappe.whitelist()
def extract_purchase_order_data(file_path: str, vendor_type: str) -> dict:
    """
    Extracts structured purchase order data from an Excel file.

    Args:
        file_path (str): Path to the Excel file
        vendor_type (str): Type of vendor (BB or FlipKart)

    Returns:
        dict: Structured purchase order data containing order number and details

    Raises:
        frappe.ValidationError: If file processing fails
    """
    try:
        file_path = frappe.local.site + file_path
        df = pd.read_excel(file_path)
        vendor_type = vendor_type.strip()

        processors = {"BB": _process_bb_order, "FlipKart": _process_flipkart_order}

        if vendor_type not in processors:
            frappe.throw(f"Unsupported vendor type: {vendor_type}")

        order_details = processors[vendor_type](df)

        return {
            "orderNumber": order_details.get("po_number", ""),
            "orderDate": order_details.get("po_date", ""),
            "orderExpiryDate": order_details.get("po_expiry", ""),
            "Customer": {
                "customerAddress": order_details.get("customer", {}).get(
                    "customer_address", ""
                ),
                "customerName": order_details.get("customer", {}).get(
                    "customer_name", ""
                ),
            },
            # 'orderDate': order_details.get('po_date', ''),
            "orderDetails": order_details.get("items", []),
        }

    except Exception as e:
        frappe.log_error(f"Purchase Order Processing Error: {str(e)}")
        frappe.throw(f"Error processing purchase order: {str(e)}")


def _process_bb_order(df: pd.DataFrame) -> dict:
    """Process BB vendor purchase order"""
    po_number = (
        df.iloc[16, 0].split(":")[1].strip()
        if "PO Number" in str(df.iloc[16, 0])
        else ""
    )
    po_date = (
        df.iloc[16, 3].split(":")[1].strip() if "PO Date" in str(df.iloc[16, 3]) else ""
    )
    po_expiry_date = (
        df.iloc[16, 7].split(":")[1].strip()
        if "PO Expiry date" in str(df.iloc[16, 7])
        else ""
    )

    customer_address = df.iloc[5, 7]
    customer_address1 = df.iloc[6, 7]
    customer_name = df.iloc[0, 0]

    # Find start row - try "S.No" first, then "SLNO"
    start_row_matches = df[df.iloc[:, 0].str.contains("S.No", na=False, case=False)]
    if len(start_row_matches) == 0:
        start_row_matches = df[df.iloc[:, 0].str.contains("SLNO", na=False, case=False)]

    if len(start_row_matches) == 0:
        frappe.throw(
            "Could not find 'S.No' or 'SLNO' column header in the purchase order"
        )

    start_row = start_row_matches.index[0]

    # Find end row
    end_row_matches = df[df.iloc[:, 3].str.contains("Total", na=False, case=False)]
    if len(end_row_matches) == 0:
        frappe.throw("Could not find 'Total' row in the purchase order")

    end_row = end_row_matches.index[0]

    item_details = _extract_item_details(df, start_row, end_row)
    items = _process_bb_items(item_details)

    return {
        "po_number": po_number,
        "po_date": po_date,
        "po_expiry": po_expiry_date,
        "customer": {
            "customer_address": str(f"{customer_address} {customer_address1}") or "",
            "customer_name": str(customer_name) or "",
        },
        "items": items,
    }


def _process_flipkart_order(df: pd.DataFrame) -> dict:
    """Process FlipKart vendor purchase order"""
    po_number = df.iloc[0, 1]

    # Flipkart shifts header columns between layouts, so read the cell next
    # to each label instead of a fixed position.
    labels = [str(v).strip().lower() for v in df.iloc[0]]

    def value_after(label: str):
        return df.iloc[0, labels.index(label) + 1] if label in labels else None

    po_date = parse_date(value_after("order date"))
    po_expiry = parse_date(value_after("po expiry"))

    customer_address = df.iloc[3, 2]
    customer_name = df.iloc[1, 1]

    # Find start row
    start_row_matches = df[df.iloc[:, 0].str.contains("S. no", na=False, case=False)]
    if len(start_row_matches) == 0:
        frappe.throw("Could not find 'S. no' column header in the purchase order")

    start_row = start_row_matches.index[0]

    # Find end row
    end_row_matches = df[df.iloc[:, 3].str.contains("Total", na=False, case=False)]
    if len(end_row_matches) == 0:
        frappe.throw("Could not find 'Total' row in the purchase order")

    end_row = end_row_matches.index[0]

    item_details = _extract_item_details(df, start_row, end_row)
    items = _process_flipkart_items(item_details)

    return {
        "po_number": po_number,
        "po_date": po_date,
        "po_expiry": po_expiry,
        "customer": {
            "customer_address": str(customer_address) or "",
            "customer_name": str(customer_name) or "",
        },
        "items": items,
    }


def _extract_item_details(
    df: pd.DataFrame, start_row: int, end_row: int
) -> pd.DataFrame:
    """Extract and prepare item details dataframe"""
    item_details = df.iloc[start_row:end_row, :]
    item_details.columns = item_details.iloc[0]
    return item_details[1:]


def _process_bb_items(item_details: pd.DataFrame) -> list:
    """Process BB vendor items"""
    items = []
    for index, row in item_details.iterrows():
        item = {
            "itemCode": row["SKU Code"],
            "itemName": row["Description"],
            "qty": row["Quantity"],
            "rate": row["Basic Cost"],
            "gst": row["GST Amount"] / row["Quantity"],
            "landing_rate": row["Landing Cost"],
            "totalAmount": row["Total Value"],
        }
        # Extract MRP if column exists (case-insensitive, like match)
        mrp_column = None
        for col in item_details.columns:
            if "MRP" in str(col).strip().upper():
                mrp_column = col
                break

        if mrp_column is not None and mrp_column in row:
            try:
                mrp_value = row[mrp_column]
                # Handle different data types
                if pd.notna(mrp_value):
                    if isinstance(mrp_value, str):
                        mrp_value = convert_string_with_inr(mrp_value)
                    item["plRate"] = float(mrp_value)
            except (ValueError, TypeError):
                # If MRP can't be converted, skip it
                pass

        items.append(item)
    return items


def _process_flipkart_items(item_details: pd.DataFrame) -> list:
    """Process FlipKart vendor items"""
    items = []
    for index, row in item_details.iterrows():
        rate = convert_string_with_inr(row["Supplier Price"])
        gst = convert_string_with_inr(row["Tax Amount"]) / row["Quantity"]

        item = {
            "itemCode": row["FSN/ISBN13"],
            "itemName": row["Title"],
            "qty": row["Quantity"],
            "rate": rate,
            "gst": gst,
            "landing_rate": rate + gst,
            "totalAmount": row["Total Amount"],
        }

        # Extract MRP if column exists (case-insensitive, like match)
        mrp_column = None
        for col in item_details.columns:
            if "MRP" in str(col).strip().upper():
                mrp_column = col
                break

        if mrp_column is not None and mrp_column in row:
            try:
                mrp_value = row[mrp_column]
                # Handle different data types
                if pd.notna(mrp_value):
                    if isinstance(mrp_value, str):
                        mrp_value = convert_string_with_inr(mrp_value)
                    item["plRate"] = float(mrp_value)
            except (ValueError, TypeError):
                # If MRP can't be converted, skip it
                pass

        items.append(item)
    return items


def convert_string_with_inr(value):
    return float(sub(r"[^0-9.]", "", value))


@frappe.whitelist()
def process_file():
    if not frappe.has_permission("File", "create"):
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    file = frappe.request.files.get("file")

    if not file:
        frappe.throw(_("No file uploaded"))

    content = file.read()
    filename = file.filename

    # Create a File document
    file_doc = frappe.new_doc("File")
    file_doc.file_name = filename
    file_doc.attached_to_name = "Administrator"
    file_doc.content = content
    file_doc.is_private = 1
    file_doc.attached_to_doctype = "OCR Document Processor"
    file_doc.insert()

    try:
        return file_doc

    except Exception as e:
        frappe.log_error(f"File Processing Error: {str(e)}")
        frappe.throw(
            _("Error processing file. Please check file format and try again.")
        )


def process_pdf(content):
    pdf_data = []
    pdf_file = io.BytesIO(content)

    try:
        pdf_reader = PyPDF2.PdfReader(pdf_file)
        for page in pdf_reader.pages:
            text = page.extract_text()
            pdf_data.append(text)

        return {"type": "pdf", "content": pdf_data}

    except Exception as e:
        frappe.log_error(f"PDF Processing Error: {str(e)}")
        raise


def process_spreadsheet(content, file_type):
    try:
        df = None
        if file_type == "text/csv":
            df = pd.read_csv(io.BytesIO(content))
        else:  # Excel files
            df = pd.read_excel(io.BytesIO(content))

        return {"type": "spreadsheet", "content": df.to_dict("records")}

    except Exception as e:
        frappe.log_error(f"Spreadsheet Processing Error: {str(e)}")
        raise


def store_processed_data(processed_data, filename):
    # Create a custom document to store processed data
    doc = frappe.new_doc("OCR Processed Data")
    doc.filename = filename
    doc.processed_data = frappe.as_json(processed_data)
    doc.processing_date = frappe.utils.now()
    doc.insert()


@frappe.whitelist()
def get_customer_addresses(customer_name):
    """Get all addresses for a specific customer

    Args:
        customer_name (str): Name of the customer

    Returns:
        list: List of address documents with key details
    """
    addresses = frappe.get_all(
        "Address",
        filters={"link_doctype": "Customer", "link_name": customer_name},
        fields=[
            "name",
            "address_title",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "country",
            "pincode",
            "phone",
            "email_id",
            "is_primary_address",
            "is_shipping_address",
        ],
    )

    return addresses


@frappe.whitelist()
def get_ocr_details(file_path, customer=None):
    file_doc = frappe.get_doc("File", {"file_url": file_path})
    if not file_doc:
        frappe.throw("File not found")

    pdf_path = file_doc.get_full_path()
    frappe.log_error(title=file_path, message=pdf_path)
    table_json = pdf_tables_to_json(pdf_path)
    frappe.log_error(title="Table JSON", message=table_json)
    data = parse_purchase_order_with_llm(table_json)
    frappe.log_error(title="Data", message=data)

    return data


@frappe.whitelist()
def extract_excel_data(file_path):
    try:
        # Read Excel file
        df = pd.read_excel(file_path)

        # Initialize response structure
        response = {"items": [], "addresses": {"delivery": {}, "company": {}}}

        # Extract item details
        items_df = df[
            ["item_code", "item_name", "qty", "rate"]
        ]  # Adjust column names as per excel structure
        for _, row in items_df.iterrows():
            item = {
                "item_code": cstr(row["item_code"]),
                "item_name": cstr(row["item_name"]),
                "qty": float(row["qty"]),
                "rate": float(row["rate"]),
            }
            response["items"].append(item)

        # Extract delivery address
        delivery_df = df[
            ["delivery_name", "delivery_address", "delivery_city", "delivery_pincode"]
        ]
        response["addresses"]["delivery"] = {
            "name": cstr(delivery_df.iloc[0]["delivery_name"]),
            "address_line1": cstr(delivery_df.iloc[0]["delivery_address"]),
            "city": cstr(delivery_df.iloc[0]["delivery_city"]),
            "pincode": cstr(delivery_df.iloc[0]["delivery_pincode"]),
        }

        # Extract company address
        company_df = df[
            ["company_name", "company_address", "company_city", "company_pincode"]
        ]
        response["addresses"]["company"] = {
            "name": cstr(company_df.iloc[0]["company_name"]),
            "address_line1": cstr(company_df.iloc[0]["company_address"]),
            "city": cstr(company_df.iloc[0]["company_city"]),
            "pincode": cstr(company_df.iloc[0]["company_pincode"]),
        }

        return response

    except Exception as e:
        frappe.log_error(f"Excel Extraction Error: {str(e)}")
        return None


@frappe.whitelist()
def get_item_details_with_fallback(args):
    """
    Custom wrapper for get_item_details that handles item not found errors gracefully.
    First tries with item_code, then falls back to using the same value as item name if not found.

    Args:
        args: JSON string or dict containing the arguments for get_item_details

    Returns:
        The result from get_item_details or empty dict if item not found
    """
    if isinstance(args, str):
        args = json.loads(args)

    item_code = args.get("item_code")
    if not item_code:
        return {"price_list_rate": 0}

    # First check if the item exists by item_code
    item_exists = frappe.db.exists("Item", item_code)

    if item_exists:
        # Item exists, safe to call original function
        try:
            return original_get_item_details(args)
        except Exception as e:
            frappe.log_error(
                f"Error getting item details for {item_code}: {str(e)}",
                "safe_get_item_details",
            )
            return {"price_list_rate": 0}
    else:
        # Item doesn't exist by code, try to find by name
        items = frappe.get_all(
            "Item", filters={"item_name": item_code}, fields=["name"]
        )

        if items and len(items) > 0:
            # Found an item with matching name, use its item code
            args["item_code"] = items[0].name
            try:
                return original_get_item_details(args)
            except Exception as e:
                frappe.log_error(
                    f"Error getting item details by name for {item_code}: {str(e)}",
                    "safe_get_item_details",
                )
                return {"price_list_rate": 0}
        else:
            # No item found by code or name
            frappe.log_error(
                f"Item not found by code or name: {item_code}", "safe_get_item_details"
            )
            return {"price_list_rate": 0}


@frappe.whitelist()
def set_value(doctype, name, fieldname):
    """
    Safely update multiple fields on a document using db.set_value.
    Expects fieldname as a dict of field:value pairs.
    """
    if not frappe.has_permission(
        doctype=doctype, ptype="write", doc=frappe.get_doc(doctype, name)
    ):
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    if isinstance(fieldname, str):
        import json

        fieldname = json.loads(fieldname)

    for key, value in fieldname.items():
        frappe.db.set_value(doctype, name, key, value)

    return {"status": "ok"}


def parse_date(*values):
    for val in values:
        try:
            # Specify dayfirst=True to interpret as DD/MM/YYYY format
            date = pd.to_datetime(val, errors="raise", dayfirst=True).date()
            return date
        except (ValueError, TypeError):
            continue
    return None


def prepare_dynamic_prompt():
    """
    Prepares a dynamic prompt for LLM based on vendor field mappings.

    Returns:
        str: A formatted prompt with vendor-specific field mappings
    """
    try:
        # Get vendor field mappings from DocType or configuration
        vendor_mappings = frappe.get_all(
            "Vendor Field Mapping",
            fields=["vendor_type", "field_name", "target_field", "description"],
            filters={"enabled": 1},
        )

        if not vendor_mappings:
            return get_default_prompt()

        # Organize mappings by vendor type
        vendors = {}
        for mapping in vendor_mappings:
            vendor_type = mapping.get("vendor_type")
            if vendor_type not in vendors:
                vendors[vendor_type] = []

            vendors[vendor_type].append(
                {
                    "field_name": mapping.get("field_name"),
                    "target_field": mapping.get("target_field"),
                    "description": mapping.get("description"),
                }
            )

        # Build the prompt
        prompt = (
            "Extract the following information from the purchase order document:\n\n"
        )
        prompt += "General fields to extract:\n"
        prompt += "- Order Number/PO Number\n"
        prompt += "- Order Date\n"
        prompt += "- Order Expiry Date (if available)\n"
        prompt += "- Customer Name\n"
        prompt += "- Customer Address\n\n"

        prompt += "For line items, extract:\n"
        prompt += "- Item Code\n"
        prompt += "- Item Name/Description\n"
        prompt += "- Quantity\n"
        prompt += "- Rate/Price\n"
        prompt += "- GST/Tax Amount\n"
        prompt += "- Total Amount\n\n"

        prompt += "Vendor-specific field mappings:\n"
        for vendor, mappings in vendors.items():
            prompt += f"\nFor {vendor} vendor:\n"
            for mapping in mappings:
                prompt += (
                    f"- '{mapping['field_name']}' maps to '{mapping['target_field']}'"
                )
                if mapping.get("description"):
                    prompt += f" ({mapping['description']})"
                prompt += "\n"

        prompt += "\nReturn the extracted data in a structured JSON format with the following schema:\n"
        prompt += """{
            "orderNumber": "string",
            "orderDate": "YYYY-MM-DD",
            "orderExpiryDate": "YYYY-MM-DD",
            "Customer": {
                "customerName": "string",
                "customerAddress": "string"
            },
            "orderDetails": [
                {
                "itemCode": "string",
                "itemName": "string",
                "qty": number,
                "rate": number,
                "gst": number,
                "landing_rate": number,
                "totalAmount": number
                }
            ]
        }"""

        return prompt

    except Exception as e:
        frappe.log_error(f"Error preparing dynamic prompt: {str(e)}")
        return get_default_prompt()


@frappe.whitelist()
def process_bulk_files(doc_ids):
    """
    Enqueue multiple OCR documents for background processing.
    doc_ids: JSON string or list of OCR Document Processor document names.
    """
    if isinstance(doc_ids, str):
        doc_ids = json.loads(doc_ids)
    if not doc_ids:
        frappe.throw(_("No documents selected for processing"))

    for doc_name in doc_ids:
        frappe.enqueue(
            method="ordercapture_ocr.api.process_single_document",
            queue="long",
            timeout=600,
            doc_name=doc_name,
        )

    frappe.msgprint(
        _("Processing {0} file(s) in background. You will be notified when complete.").format(
            len(doc_ids)
        ),
        indicator="blue",
        alert=True,
    )
    return {"enqueued": len(doc_ids)}


def process_single_document(doc_name):
    """
    Process a single OCR Document Processor document. Called via frappe.enqueue.
    """
    try:
        doc = frappe.get_doc("OCR Document Processor", doc_name)
        if not doc.file_path:
            frappe.db.set_value(
                "OCR Document Processor", doc_name, "status", "Failed"
            )
            frappe.db.commit()
            return

        file_path = doc.file_path
        customer = doc.customer or ""
        vendor_type = doc.vendor_type or "BB"

        ocr_model = frappe.db.get_single_value(
            "Order Capture OCR Configuration", "ocr_model"
        )
        file_extension = file_path.split(".")[-1].lower() if file_path else ""

        result = None
        if file_extension == "pdf":
            if ocr_model == "Gemini":
                from ordercapture_ocr.gemini_ocr.api import extract_structured_data

                result = extract_structured_data(
                    file_path=file_path, customer=customer
                )
            else:
                result = get_ocr_details(
                    file_path=file_path, customer=customer
                )
        else:
            result = extract_purchase_order_data(
                file_path=file_path, vendor_type=vendor_type
            )

        if result and result.get("orderDetails"):
            frappe.db.set_value(
                "OCR Document Processor",
                doc_name,
                {
                    "processed_json": json.dumps(result),
                    "customer_address": doc.customer_address,
                    "status": "Processed",
                },
            )
            frappe.db.commit()
        else:
            frappe.db.set_value(
                "OCR Document Processor", doc_name, "status", "Failed"
            )
            frappe.db.commit()
    except Exception as e:
        frappe.log_error(
            title=f"Bulk OCR Processing Error: {doc_name}",
            message=frappe.get_traceback(),
        )
        frappe.db.set_value(
            "OCR Document Processor", doc_name, "status", "Failed"
        )
        frappe.db.commit()


def get_default_prompt():
    """
    Returns a default prompt when vendor mappings are not available

    Returns:
        str: Default prompt for LLM
    """
    return """Extract the following information from the purchase order document:
- Order Number/PO Number
- Order Date
- Order Expiry Date (if available)
- Customer Name
- Customer Address
- Line items with Item Code, Item Name, Quantity, Rate, GST Amount, and Total Amount

Return the extracted data in a structured JSON format."""
