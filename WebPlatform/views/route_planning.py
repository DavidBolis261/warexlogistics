import streamlit as st
import pandas as pd
from html import escape
import pydeck as pdk
from datetime import datetime

from config.constants import ZONE_MAPPING, SUBURB_COORDS
from utils.google_maps import geocode_address, get_route_polyline, decode_polyline


def render(orders_df, drivers_df, runs_df, data_manager):
    st.markdown('<div class="section-header">Route Planning & Runs</div>', unsafe_allow_html=True)

    # Route Visualization Section
    if not runs_df.empty:
        active_runs = runs_df[runs_df['status'] == 'active'] if 'status' in runs_df.columns else runs_df

        if not active_runs.empty:
            st.markdown("### Active Routes Map")

            # Select a run to visualize
            run_options = (
                active_runs['run_id'].astype(str) + ' - ' +
                active_runs['driver_name'].fillna('Unassigned') + ' (' +
                active_runs['zone'].fillna('') + ')'
            ).tolist()

            selected_run_display = st.selectbox("Select Run to Visualize", run_options, key="route_viz_select")

            if selected_run_display:
                # Extract run_id from selection
                selected_run_id = selected_run_display.split(' - ')[0]
                run_row = active_runs[active_runs['run_id'] == selected_run_id].iloc[0]

                # Get orders for this run
                run_orders = data_manager.get_run_orders(selected_run_id)
                if not run_orders.empty:
                    run_orders = run_orders[run_orders.status.isin(['allocated','in_transit']) &
                                            (run_orders.driver_id == run_row.driver_id)]

                if not run_orders.empty:
                    st.dataframe(run_orders[['stop_sequence','order_id','customer','address','suburb','status']],
                                 use_container_width=True, hide_index=True)
                    # Geocode all stops
                    waypoints = []
                    map_markers = []

                    for idx, order in run_orders.iterrows():
                        address = order.get('address', '')
                        suburb = order.get('suburb', '')
                        state = order.get('state', 'NSW')
                        postcode = order.get('postcode', '')

                        # Geocode
                        coords = geocode_address(address, suburb, state, postcode)

                        # Fallback to suburb coords
                        if not coords:
                            coords = SUBURB_COORDS.get((suburb or '').title())

                        if coords:
                            lat, lng = coords
                            waypoints.append({'lat': lat, 'lng': lng})

                            # Add marker
                            map_markers.append({
                                'lat': lat,
                                'lng': lng,
                                'order_id': order.get('order_id', ''),
                                'customer': order.get('customer', ''),
                                'address': f"{address}, {suburb} {postcode}",
                                'stop_number': str(order['stop_sequence']),
                                'color': [16, 185, 129, 200],  # Green
                                'size': 120
                            })

                    if len(waypoints) < len(run_orders):
                        st.caption(f'{len(run_orders)-len(waypoints)} stops have no map coordinates. They remain on the run.')
                    if waypoints:
                        # Get route polyline from Google
                        polyline = get_route_polyline(waypoints) if len(waypoints)>1 else None
                        route_coords = []

                        if polyline:
                            # Decode polyline into coordinates
                            route_coords = decode_polyline(polyline)

                        # Create map layers
                        layers = []

                        # Route line layer
                        if route_coords:
                            route_df = pd.DataFrame([
                                {'lat': lat, 'lng': lng} for lat, lng in route_coords
                            ])

                            # Create path layer
                            path_layer = pdk.Layer(
                                'PathLayer',
                                data=[{'path': [[lng, lat] for lat, lng in route_coords]}],
                                get_path='path',
                                get_color=[59, 130, 246, 200],  # Blue
                                width_scale=20,
                                width_min_pixels=3,
                                pickable=False,
                            )
                            layers.append(path_layer)

                        # Markers layer
                        if map_markers:
                            markers_df = pd.DataFrame(map_markers)

                            marker_layer = pdk.Layer(
                                'ScatterplotLayer',
                                data=markers_df,
                                get_position='[lng, lat]',
                                get_color='color',
                                get_radius='size',
                                pickable=True,
                                auto_highlight=True,
                            )
                            layers.append(marker_layer)

                            # Text layer for stop numbers
                            text_layer = pdk.Layer(
                                'TextLayer',
                                data=markers_df,
                                get_position='[lng, lat]',
                                get_text='stop_number',
                                get_color=[255, 255, 255, 255],
                                get_size=16,
                                get_alignment_baseline="'center'",
                                pickable=False,
                            )
                            layers.append(text_layer)

                            # Calculate center
                            center_lat = markers_df['lat'].mean()
                            center_lng = markers_df['lng'].mean()

                            # View state
                            view_state = pdk.ViewState(
                                latitude=center_lat,
                                longitude=center_lng,
                                zoom=12,
                                pitch=0,
                            )

                            # Tooltip
                            tooltip = {
                                "text": "Stop #{stop_number} · {order_id} · {customer} · {address}",
                                "style": {
                                    "backgroundColor": "rgba(0,0,0,0.8)",
                                    "color": "white",
                                    "fontSize": "12px",
                                    "padding": "10px"
                                }
                            }

                            # Render map (without mapbox to avoid token requirement)
                            r = pdk.Deck(
                                layers=layers,
                                initial_view_state=view_state,
                                tooltip=tooltip,
                                map_style=pdk.map_styles.CARTO_DARK,
                            )

                            st.pydeck_chart(r, use_container_width=True)

                            # Route summary
                            st.markdown(f"""
                            <div style="margin-top: 0.5rem; padding: 1rem; background: rgba(16, 185, 129, 0.1); border-radius: 8px; border: 1px solid rgba(16, 185, 129, 0.3);">
                                <strong>Route Summary:</strong> {len(waypoints)} stops for {run_row.get('driver_name', 'Driver')} in {run_row.get('zone', 'Unknown Zone')}
                            </div>
                            """, unsafe_allow_html=True)
                        else:
                            st.info("No mapped stops. Check the addresses and map configuration.")
                    else:
                        st.info(f"No valid stops found for this run. Make sure orders have valid addresses.")
                else:
                    st.info("No orders allocated to this run yet.")

            st.markdown("<br>", unsafe_allow_html=True)

    col1, col2 = st.columns([2, 1])

    with col1:
        st.markdown("### Create New Run")

        from data.order_queries import planning_zone, zone_lookup
        zones = data_manager.get_zones()
        lookup = zone_lookup(zones)
        eligible = orders_df.copy()
        if not eligible.empty:
            eligible = eligible[eligible.status.isin(['pending','allocated'])].copy()
        eligible['planning_zone'] = [planning_zone(r.get('zone'), r.get('suburb'), lookup)
                                     for _, r in eligible.iterrows()]
        choices = sorted(set(zones.zone_name) | set(eligible.planning_zone) | {'Unzoned'})
        counts = eligible.planning_zone.value_counts().to_dict()
        selected_zone = st.selectbox("Select Zone", ["All zones"] + choices,
            format_func=lambda z: f"{z} ({len(eligible) if z=='All zones' else counts.get(z,0)})")
        zone_orders = eligible if selected_zone == "All zones" else eligible[eligible.planning_zone == selected_zone]
        st.caption("Unzoned includes every suburb without a zone. Override the zone in Orders.")
        if drivers_df.empty:
            st.info('Add a driver to create a run.')
        else:
            names = drivers_df.set_index('driver_id').name.to_dict()
            driver_id = st.selectbox('Assign Driver', list(names), format_func=lambda d:f'{names[d]} · {d}')
            assigned_driver = names[driver_id]
            if not zone_orders.empty:
                zone_orders = zone_orders[zone_orders.driver_id.fillna('').isin(['',driver_id])]
        st.info(f"{len(zone_orders)} eligible orders in {selected_zone}")

        if zone_orders.empty:
            st.warning("No more stops for this driver and zone.")
        else:
            max_stops = int(data_manager.get_setting('max_stops_per_run', '15'))
            if 'max_stops' in zones and selected_zone in zones.zone_name.values:
                max_stops = min(max_stops, int(zones.set_index('zone_name').loc[selected_zone,'max_stops']))
            st.caption(f"Planning target: up to {max_stops} stops · {data_manager.get_setting('max_run_duration', '4')} hours")
            selected_order_ids = st.multiselect(
                "Select orders for this run",
                zone_orders['order_id'].tolist(),
                default=zone_orders['order_id'].tolist()[:max_stops] if len(zone_orders) > 0 else []
            )

            if not drivers_df.empty:
                # Show selected orders summary
                if selected_order_ids:
                    st.markdown(f"**Run Summary:** {len(selected_order_ids)} stops for {assigned_driver} in {selected_zone}")

                    # Show the selected orders
                    selected_details = zone_orders.set_index('order_id',drop=False).loc[selected_order_ids]
                    for _, order in selected_details.iterrows():
                        st.markdown(f"""
                        <div style="padding: 0.5rem; margin: 0.25rem 0; background: rgba(255,255,255,0.05); border-radius: 6px; font-size: 0.85rem;">
                            <strong>{order['order_id']}</strong> &bull; {escape(str(order['customer']))} &bull; {escape(str(order['address']))}, {escape(str(order['suburb']))}
                        </div>
                        """, unsafe_allow_html=True)

                if st.button("Create Run", use_container_width=True, type="primary",
                             disabled=not selected_order_ids or len(selected_order_ids) > max_stops):
                    if not selected_order_ids:
                        st.error("Select at least one order for the run.")
                    else:
                        run_zones = selected_details.planning_zone.unique()
                        result = data_manager.create_run(
                            zone=run_zones[0] if len(run_zones)==1 else 'Multiple zones',
                            driver_id=driver_id,
                            driver_name=assigned_driver,
                            order_ids=selected_order_ids,
                        )
                        if result.get('success'):
                            st.success(f"Run {result['run_id']} created with {len(selected_order_ids)} stops assigned to {assigned_driver}")
                            st.rerun()
                        else:
                            st.error(result.get("error", "Failed to create run."))

    with col2:
        st.markdown("### Active Runs")

        if runs_df.empty:
            st.info("No runs yet. Create your first run.")
        else:
            active_runs = runs_df[runs_df['status'] == 'active'] if 'status' in runs_df.columns else runs_df

            if active_runs.empty:
                st.info("No active runs.")
            else:
                for _, run in active_runs.iterrows():
                    progress = run.get('progress', 0)
                    progress_color = "#10b981" if progress > 70 else "#fbbf24" if progress > 40 else "#3b82f6"
                    completed = run.get('completed', 0)
                    total_stops = run.get('total_stops', 0)

                    st.markdown(f"""
                    <div class="order-card">
                        <div class="order-id">{run['run_id']}</div>
                        <div class="order-customer">{escape(str(run.get('driver_name', 'Unassigned')))}</div>
                        <div class="order-address">{escape(str(run.get('zone', '')))} &bull; {completed}/{total_stops} stops</div>
                        <div style="margin-top: 0.75rem; background: rgba(255,255,255,0.1); border-radius: 4px; height: 6px; overflow: hidden;">
                            <div style="background: {progress_color}; height: 100%; width: {progress}%;"></div>
                        </div>
                    </div>
                    """, unsafe_allow_html=True)

                    # Action buttons per run
                    st.caption('Progress updates automatically as drivers finish deliveries.')
                    col_b, col_c = st.columns(2)
                    with col_b:
                        if st.button("Complete", key=f"complete_{run['run_id']}",
                                     use_container_width=True):
                            if not data_manager.complete_run(run['run_id'])['success']:
                                st.warning('Every stop needs a delivered or failed outcome first.')
                                st.stop()
                            st.success(f"Run {run['run_id']} completed!")
                            st.rerun()
                    with col_c:
                        if st.button("Cancel", key=f"cancel_run_{run['run_id']}",
                                     use_container_width=True):
                            if not data_manager.cancel_run(run['run_id'])['success']:
                                st.warning('This run has already closed.')
                                st.stop()
                            st.info(f"Run {run['run_id']} cancelled. Unfinished stops returned to pending.")
                            st.rerun()

    # Completed / Cancelled Runs
    if not runs_df.empty and 'status' in runs_df.columns:
        past_runs = runs_df[runs_df['status'].isin(['completed', 'cancelled'])]
        if not past_runs.empty:
            st.markdown("<br>", unsafe_allow_html=True)
            st.markdown("### Past Runs")

            for _, run in past_runs.head(10).iterrows():
                status_color = "#10b981" if run['status'] == 'completed' else "#ef4444"
                st.markdown(f"""
                <div class="order-card">
                    <div style="display: flex; justify-content: space-between;">
                        <div>
                            <div class="order-id">{run['run_id']}</div>
                            <div class="order-customer">{escape(str(run.get('driver_name', '')))} &bull; {escape(str(run.get('zone', '')))}</div>
                            <div class="order-address">{run.get('completed', 0)}/{run.get('total_stops', 0)} stops</div>
                        </div>
                        <span class="status-badge" style="color: {status_color};">{run['status']}</span>
                    </div>
                </div>
                """, unsafe_allow_html=True)
