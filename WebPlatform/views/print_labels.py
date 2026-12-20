"""
Print shipping labels view.
"""

import streamlit as st
import streamlit.components.v1 as components
from utils.qr_code import generate_shipping_label_html


def parcel_labels(order):
    import re
    # Live carrier bookings have parcel-specific tracking codes, even for a single parcel.
    tracking = str(order.get('tracking_number') or '')
    if re.fullmatch(r'WRX-[0-9A-F]{24}', tracking) and tracking == order['order_id']:
        count = int(order['parcels'])
        for idx in range(1, count+1):
            yield dict(order, order_id=f"{tracking}-{idx:03d}", parcels=f"{idx} of {count}")
    else:
        yield order


def render(data_manager):
    """Render print labels page."""
    st.markdown('<div class="section-header">Print Shipping Labels</div>', unsafe_allow_html=True)

    from data.order_queries import orders, zone_lookup, planning_zone
    zones = data_manager.get_zones()
    lookup = zone_lookup(zones)
    sql = hasattr(data_manager.store,'engine') and data_manager.data_mode != 'demo'
    if sql:
        options = data_manager.access.execute("""SELECT DISTINCT driver_id,zone FROM orders
            WHERE driver_id IS NOT NULL OR zone IS NOT NULL""",read=True)
    else:
        frame = data_manager.get_orders()
        options = frame.to_dict('records')
    drivers = sorted({r['driver_id'] for r in options if r.get('driver_id')})
    areas = sorted(set(zones.zone_name) | {r['zone'] for r in options if r.get('zone')} | {'Unzoned'})
    col1,col2,col3 = st.columns(3)
    states = col1.multiselect('Status',['pending','allocated','in_transit','delivered','failed'],
                              default=['pending','allocated'])
    selected = col2.multiselect('Driver',drivers)
    regions = col3.multiselect('Zone',areas)
    query = st.text_input('Find a label',placeholder='Tracking number or customer')
    filters = (states, selected, regions, query)
    if st.session_state.get('print_filters') != filters:
        st.session_state.print_filters = filters
        st.session_state.batch = 1
    batch = st.session_state.batch
    if sql:
        filtered_df,total = orders(data_manager.store.engine,statuses=states,drivers=selected,
                                   zones=regions,lookup=lookup,search=query,page=batch,size=25)
    else:
        if states and not frame.empty:
            frame = frame[frame.status.isin(states)]
        if selected and not frame.empty:
            frame = frame[frame.driver_id.isin(selected)]
        if regions and not frame.empty:
            frame = frame[frame.apply(lambda row:planning_zone(row.get('zone'),row.get('suburb'),lookup)
                                      in regions,axis=1)]
        if query and not frame.empty:
            frame = frame[frame.astype(str).agg(' '.join,axis=1).str.contains(query,case=False,regex=False)]
        total = len(frame)
        batch = min(batch, max(1,(total+24)//25))
        filtered_df = frame.iloc[(batch-1)*25:batch*25]
    if filtered_df.empty:
        st.info('No matching labels.')
        return
    batches = (total+24)//25
    batch = min(batch,batches)
    left,middle,right = st.columns([1,2,1])
    if left.button('Previous batch',disabled=batch==1):
        st.session_state.batch = batch-1
        st.rerun()
    middle.caption(f'{total:,} matching orders · Batch {batch} of {batches} · Up to 25 orders each')
    if right.button('Next batch',disabled=batch==batches):
        st.session_state.batch = batch+1
        st.rerun()
    st.markdown("### Label preview")

    label_count = 0
    all_labels_inner_html = ""
    for _, order in filtered_df.iterrows():
        order_dict = order.to_dict()
        for parcel in parcel_labels(order_dict):
            label_count += 1
            all_labels_inner_html += generate_shipping_label_html(parcel)

    # Render all labels in an iframe with scroll
    label_height = min(800, len(filtered_df) * 350)
    components.html(f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            body {{ margin: 0; padding: 20px; background: #f5f5f5; font-family: sans-serif; }}
            .label-count {{ font-size: 14px; color: #555; margin-bottom: 16px; }}
        </style>
    </head>
    <body>
        <div class="label-count">{len(filtered_df)} order(s) shown below</div>
        {all_labels_inner_html}
    </body>
    </html>
    """, height=max(400, label_height), scrolling=True)

    # Print / Download button
    if st.button("🖨️ Prepare this batch for print", type="primary", use_container_width=True):
        # Generate all labels
        all_labels_html = """
        <!DOCTYPE html>
        <html>
        <head>
            <title>Shipping Labels</title>
            <style>
                @media print {
                    @page {
                        size: 4in 6in;
                        margin: 0;
                    }
                    body {
                        margin: 0;
                        padding: 0;
                    }
                }
            </style>
        </head>
        <body>
        """

        all_labels_html += all_labels_inner_html
        all_labels_html += """
        </body>
        </html>
        """

        # Create download button
        st.download_button(
            label="📥 Download Labels as HTML",
            data=all_labels_html,
            file_name="shipping_labels.html",
            mime="text/html",
            use_container_width=True
        )

        st.success(f"✅ Generated {label_count} shipping labels! Download the HTML file and open it in your browser, then use Ctrl+P (or Cmd+P) to print.")
