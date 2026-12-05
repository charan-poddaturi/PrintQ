import math
import re


def parse_page_range(page_range_str, total_pages):
    """
    Parse a page range string like "1-5,8" into a set of valid page numbers.

    - None or empty string -> return set(range(1, total_pages+1))
    - Split by comma; each part is either a single number or a range X-Y
    - Clamp to [1, total_pages], skip 0 and negatives
    - Return set of ints
    """
    if not page_range_str or page_range_str.strip() == "":
        return set(range(1, total_pages + 1))

    pages = set()
    parts = page_range_str.split(",")
    for part in parts:
        part = part.strip()
        if not part:
            continue
        # Check if it is a range like "X-Y"
        range_match = re.match(r'^(\d+)-(\d+)$', part)
        if range_match:
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            for p in range(start, end + 1):
                if 1 <= p <= total_pages:
                    pages.add(p)
        else:
            # Single page number
            single_match = re.match(r'^(\d+)$', part)
            if single_match:
                p = int(single_match.group(1))
                if 1 <= p <= total_pages:
                    pages.add(p)

    return pages


def calculate_job_price(files, pricing_rules, min_order=0.0):
    """
    Calculate the total price for a job.

    files: list of dicts with keys:
        filename (str), page_count (int), color_mode (str), sides (str),
        paper_size (str), copies (int), pages_per_sheet (int),
        page_range (str or None), binding_price (float)

    pricing_rules: list of dicts with keys:
        color_mode (str), sides (str), paper_size (str), price_per_page (float)

    Returns: (total_price: float, breakdown: list of dicts)
    """
    # Build a lookup dict from pricing rules
    rule_lookup = {}
    for rule in pricing_rules:
        key = (
            rule["color_mode"].lower(),
            rule["sides"].lower(),
            rule["paper_size"].upper(),
        )
        rule_lookup[key] = rule["price_per_page"]

    breakdown = []
    total = 0.0

    for f in files:
        filename = f.get("filename", "unknown")
        page_count = int(f.get("page_count", 0))
        color_mode = f.get("color_mode", "bw").lower()
        sides = f.get("sides", "single").lower()
        paper_size = f.get("paper_size", "A4").upper()
        copies = int(f.get("copies", 1))
        pages_per_sheet = int(f.get("pages_per_sheet", 1))
        page_range = f.get("page_range", None)
        binding_price = float(f.get("binding_price", 0.0))

        # Clamp pages_per_sheet to at least 1
        if pages_per_sheet < 1:
            pages_per_sheet = 1

        # 1. Resolve selected pages
        selected_pages_set = parse_page_range(page_range, page_count)
        pages_selected = len(selected_pages_set)
        if pages_selected <= 0:
            raise ValueError(
                f"Page range '{page_range or ''}' selected 0 valid pages (document has {page_count} pages)"
            )

        # 2. Effective pages after pages-per-sheet
        effective_pages = math.ceil(pages_selected / pages_per_sheet) if pages_selected > 0 else 0

        # 3. Find matching pricing rule
        key = (color_mode, sides, paper_size)
        if key not in rule_lookup:
            raise ValueError(
                f"No pricing rule found for color_mode='{color_mode}', "
                f"sides='{sides}', paper_size='{paper_size}'"
            )
        price_per_page = rule_lookup[key]

        # 4. Calculate file price
        file_price = effective_pages * price_per_page * copies + binding_price
        subtotal = round(file_price, 2)
        total += file_price

        breakdown.append({
            "filename": filename,
            "pages_selected": pages_selected,
            "pages_per_sheet": pages_per_sheet,
            "effective_pages": effective_pages,
            "copies": copies,
            "price_per_page": price_per_page,
            "binding_price": binding_price,
            "subtotal": subtotal,
        })

    # Apply minimum order
    if total < min_order:
        total = min_order

    return round(total, 2), breakdown
