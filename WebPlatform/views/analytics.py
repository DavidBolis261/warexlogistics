import streamlit as st
import pandas as pd
from datetime import datetime, timedelta

from zoneinfo import ZoneInfo
from data.order_queries import planning_zone, zone_lookup


def render(orders_df, drivers_df, data_manager):
    st.markdown('<div class="section-header">Performance Analytics</div>', unsafe_allow_html=True)

    # ── Date range selector ──────────────────────────────────
    col1, col2, col3 = st.columns([1, 1, 2])
    with col3:
        st.markdown("<br>", unsafe_allow_html=True)
        quick = st.selectbox(
            "Quick select",
            ["Custom", "Last 7 days", "Last 30 days", "This month", "Last 90 days"],
            index=1,
        )

    # Compute default start/end from quick select
    today = datetime.now(ZoneInfo('Australia/Sydney')).date()
    if quick == "Last 7 days":
        default_start = today - timedelta(days=6)
        default_end = today
    elif quick == "Last 30 days":
        default_start = today - timedelta(days=29)
        default_end = today
    elif quick == "This month":
        default_start = today.replace(day=1)
        default_end = today
    elif quick == "Last 90 days":
        default_start = today - timedelta(days=89)
        default_end = today
    else:
        default_start = today - timedelta(days=29)
        default_end = today

    with col1:
        start_date = st.date_input("From", default_start)
    with col2:
        end_date = st.date_input("To", default_end)

    # ── Filter orders by date range ──────────────────────────
    if end_date < start_date:
        st.warning("Choose an end date on or after the start date.")
        return
    if orders_df is None:
        from sqlalchemy import text
        with data_manager.store.engine.connect() as db:
            result = db.execute(text("""SELECT created_at::date AS _date,status,service_level,
                lower(trim(suburb)) AS suburb,zone,count(*) AS qty FROM orders
                WHERE created_at>=:start AND created_at<:end
                GROUP BY 1,2,3,4,5"""), dict(start=start_date,end=end_date+timedelta(days=1)))
            filtered_df = pd.DataFrame(result.fetchall(), columns=result.keys())
    else:
        filtered_df = orders_df.copy()
        if not filtered_df.empty:
            column = 'created_at' if 'created_at' in filtered_df else 'order_date'
            filtered_df['_date'] = pd.to_datetime(filtered_df[column], errors='coerce').dt.date
            filtered_df = filtered_df[filtered_df['_date'].between(start_date, end_date)].copy()
            filtered_df['qty'] = 1

    # ── Key performance metrics ──────────────────────────────
    if not filtered_df.empty and 'status' in filtered_df.columns:
        total_orders = int(filtered_df.qty.sum())
        total_delivered = int(filtered_df.loc[filtered_df.status=='delivered','qty'].sum())
        total_pending = int(filtered_df.loc[filtered_df.status=='pending','qty'].sum())
        failed_count = int(filtered_df.loc[filtered_df.status=='failed','qty'].sum())
        success_rate = round(total_delivered / total_orders * 100, 1) if total_orders > 0 else 0
    else:
        total_orders = total_delivered = total_pending = failed_count = 0
        success_rate = 0

    col1, col2, col3, col4, col5 = st.columns(5)

    with col1:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{total_orders}</div>
            <div class="metric-label">Total Orders</div>
        </div>
        """, unsafe_allow_html=True)

    with col2:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{success_rate}%</div>
            <div class="metric-label">Success Rate</div>
        </div>
        """, unsafe_allow_html=True)

    with col3:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{total_delivered}</div>
            <div class="metric-label">Delivered</div>
        </div>
        """, unsafe_allow_html=True)

    with col4:
        avg_rating = round(drivers_df['rating'].mean(), 1) if not drivers_df.empty and 'rating' in drivers_df.columns else 0
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{avg_rating}</div>
            <div class="metric-label">Avg Driver Rating</div>
        </div>
        """, unsafe_allow_html=True)

    with col5:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{failed_count}</div>
            <div class="metric-label">Failed</div>
        </div>
        """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    # ── Charts ───────────────────────────────────────────────
    col1, col2 = st.columns(2)

    with col1:
        st.markdown("### Orders Over Time")

        if not filtered_df.empty and '_date' in filtered_df.columns:
            daily = (
                filtered_df
                .groupby('_date')
                ['qty'].sum()
                .reset_index(name='Orders')
            )
            daily.columns = ['Date', 'Orders']
            daily['Date'] = pd.to_datetime(daily['Date'])
            daily = daily.sort_values('Date')
            st.line_chart(daily.set_index('Date'), use_container_width=True)
        else:
            st.info("No order data in the selected date range.")

    with col2:
        st.markdown("### Orders by Zone")

        if not filtered_df.empty and 'suburb' in filtered_df.columns:
            lookup = zone_lookup(data_manager.get_zones())
            filtered_df['_zone'] = [planning_zone(row.get('zone'),row.get('suburb'),lookup)
                                    for row in filtered_df.to_dict('records')]
            zone_counts = (
                filtered_df
                .groupby('_zone')
                ['qty'].sum()
                .reset_index(name='Orders')
            )
            zone_counts.columns = ['Zone', 'Orders']
            zone_counts = zone_counts.sort_values('Orders', ascending=False)
            st.bar_chart(zone_counts.set_index('Zone'), use_container_width=True)
        else:
            st.info("No order data to display zone breakdown.")

    st.markdown("<br>", unsafe_allow_html=True)

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("### Service Level Distribution")

        if not filtered_df.empty and 'service_level' in filtered_df.columns:
            service_counts = filtered_df.groupby('service_level').qty.sum().sort_values(ascending=False)
            service_data = pd.DataFrame({
                'Service': service_counts.index.str.capitalize(),
                'Count': service_counts.values
            })
            st.bar_chart(service_data.set_index('Service'), use_container_width=True)
        else:
            st.info("No order data for service level breakdown.")

    with col2:
        st.markdown("### Order Status Breakdown")

        if not filtered_df.empty and 'status' in filtered_df.columns:
            status_counts = filtered_df.groupby('status').qty.sum().sort_values(ascending=False)
            status_data = pd.DataFrame({
                'Status': status_counts.index.str.replace('_', ' ').str.capitalize(),
                'Count': status_counts.values
            })
            st.bar_chart(status_data.set_index('Status'), use_container_width=True)
        else:
            st.info("No order data for status breakdown.")

    st.markdown("<br>", unsafe_allow_html=True)

    # ── Driver Performance ───────────────────────────────────
    st.markdown("### Driver Performance")

    if not drivers_df.empty:
        perf_cols = ['name']
        display_cols = ['Driver']

        if 'deliveries_today' in drivers_df.columns:
            perf_cols.append('deliveries_today')
            display_cols.append('Deliveries')
        if 'active_orders' in drivers_df.columns:
            perf_cols.append('active_orders')
            display_cols.append('Active')
        if 'success_rate' in drivers_df.columns:
            perf_cols.append('success_rate')
            display_cols.append('Success %')
        if 'rating' in drivers_df.columns:
            perf_cols.append('rating')
            display_cols.append('Rating')
        if 'status' in drivers_df.columns:
            perf_cols.append('status')
            display_cols.append('Status')

        driver_perf = drivers_df[perf_cols].copy()
        driver_perf.columns = display_cols

        if 'Success %' in driver_perf.columns:
            import numpy as np
            sr = driver_perf['Success %']
            driver_perf['Success %'] = np.where(sr <= 1, (sr * 100).round(1), sr.round(1))

        sort_col = 'Deliveries' if 'Deliveries' in driver_perf.columns else 'Driver'
        st.dataframe(
            driver_perf.sort_values(sort_col, ascending=False),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No drivers registered yet. Add drivers in the Drivers tab.")

    # ── API Log ──────────────────────────────────────────────
    st.markdown("<br>", unsafe_allow_html=True)

    api_log = data_manager.get_api_log()
    if not api_log.empty:
        st.markdown("### API Operation Log")
        st.dataframe(api_log.head(20).filter(items=['timestamp','operation','success','status_code']), use_container_width=True, hide_index=True)
