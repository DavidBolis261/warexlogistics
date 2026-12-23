"""Run display counts. The persisted completed value is successful deliveries only."""


def stop_summary(run):
    delivered = int(run.get('completed', 0) or 0)
    total = int(run.get('total_stops', 0) or 0)
    if run.get('status') == 'cancelled':
        # Released orders may have since failed on another run.
        return f"{delivered} delivered · {total} originally assigned"
    failed = int(run.get('failed_stops', 0) or 0)
    return f"{delivered + failed}/{total} stops finished · {delivered} delivered · {failed} failed"
