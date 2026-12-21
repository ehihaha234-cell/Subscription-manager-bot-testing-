"""Shared formatting for manual-payment pages."""


def upi_display_lines(upi_id: str = "", upi_name: str = "", *, id_label: str = "UPI ID", name_label: str = "UPI Name") -> str:
    """Show both UPI fields when either is configured; otherwise show neither."""
    upi_id = str(upi_id or "").strip()
    upi_name = str(upi_name or "").strip()
    if not upi_id and not upi_name:
        return ""
    return f"{name_label}: {upi_name or 'Not Available'}\n{id_label}: {upi_id or 'Not Available'}"


def compose_manual_payment_text(*, header: str = "", title: str = "Manual Payment", plan: str = "", amount: str = "", duration: str = "", upi_id: str = "", upi_name: str = "", footer: str = "") -> str:
    parts = []
    header = str(header or "").strip()
    parts.append(title)
    if plan:
        parts.append(f"Plan: {plan}")
    if amount:
        parts.append(f"Amount: {amount}")
    if duration:
        parts.append(f"Duration: {duration}")
    upi = upi_display_lines(upi_id, upi_name)
    if upi:
        parts.append(upi)
    if header:
        parts.append(header)
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)
