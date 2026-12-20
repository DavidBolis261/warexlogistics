import streamlit as st
from datetime import datetime
import os
import secrets

TRACKING_STATUSES = ['pending', 'in_transit', 'delivered']
STATUS_LABELS = {
    'pending': 'Order Placed',
    'in_transit': 'Out For Delivery',
    'delivered': 'Delivered',
}



def render_tracking_page(dm, company_name):
    """Public-facing tracking page for customers."""

    # Admin login button in top right
    col_spacer, col_login = st.columns([5, 1])
    with col_login:
        if st.button("Sign in", use_container_width=True):
            st.session_state.show_login = True
            st.rerun()

    left, right = st.columns(2)
    with left:
        st.link_button('Partner portal', '/?portal=partner', use_container_width=True)
    with right:
        st.link_button('Driver portal', '/?portal=driver', use_container_width=True)

    # Header
    # logo_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'warex_logo.png')
    # st.markdown('<div style="text-align: center; padding: 2rem 0 0;">', unsafe_allow_html=True)
    # col_l, col_img, col_r = st.columns([3, 1, 3])
    # with col_img:
    #     if os.path.exists(logo_path):
    #         st.image(logo_path, width=100)
    st.markdown(f"""
    <div style="text-align: center; padding: 0.25rem 0 1rem;">
        <div style="font-family: 'DM Sans', sans-serif; font-size: 2rem; font-weight: 700; color: #1a1a1a; margin-top: 0.5rem;">
            {company_name}
        </div>
        <div style="font-family: 'Space Mono', monospace; font-size: 0.85rem; color: #6b7280; margin-top: 0.5rem; text-transform: uppercase; letter-spacing: 2px;">
            Track Your Delivery
        </div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    # Search box centered
    col_pad_l, col_search, col_pad_r = st.columns([1, 2, 1])
    with col_search:
        tracking_input = st.text_input(
            "Tracking Number",
            value=st.query_params.get("tracking", ""),
            placeholder="e.g. WRX-2602-A3F7B1",
            label_visibility="collapsed",
        )
        track_btn = st.button("Track Order", use_container_width=True, type="primary")

    # Search logic
    if (track_btn or st.query_params.get("tracking")) and tracking_input:
        tracking_input = tracking_input.strip().upper()
        order = dm.get_order_by_tracking(tracking_input)

        if order:
            _render_tracking_result(order, company_name)
        else:
            st.markdown("<br>", unsafe_allow_html=True)
            col_pad_l2, col_msg, col_pad_r2 = st.columns([1, 2, 1])
            with col_msg:
                st.error("No order found with that tracking number. Please check and try again.")

    elif track_btn and not tracking_input:
        col_pad_l2, col_msg, col_pad_r2 = st.columns([1, 2, 1])
        with col_msg:
            st.warning("Please enter a tracking number.")

    # Footer
    st.markdown(f"""
    <div style="text-align: center; padding: 3rem 0 1rem; margin-top: 3rem;">
        <div style="font-family: 'Space Mono', monospace; font-size: 0.7rem; color: #9ca3af;">
            {company_name} &bull; Powered by Warex Logistics
        </div>
    </div>
    """, unsafe_allow_html=True)


def _render_tracking_result(order, company_name):
    """Display the tracking result card with status timeline."""
    status = order.get('status', 'pending')

    st.markdown("<br>", unsafe_allow_html=True)

    col_pad_l, col_result, col_pad_r = st.columns([1, 2, 1])
    with col_result:
        # Tracking number header
        st.markdown(f"""
        <div style="text-align: center; margin-bottom: 1.5rem;">
            <div style="font-family: 'Space Mono', monospace; font-size: 0.8rem; color: #6b7280; text-transform: uppercase; letter-spacing: 1px;">
                Tracking Number
            </div>
            <div style="font-family: 'Space Mono', monospace; font-size: 1.5rem; font-weight: 700; color: #F5B800; margin-top: 0.25rem;">
                {order.get('tracking_number', 'N/A')}
            </div>
        </div>
        """, unsafe_allow_html=True)

        # Build status timeline HTML inline (avoids Streamlit nested unsafe_allow_html issues)
        if status == 'failed':
            timeline_html = (
                '<div style="text-align: center; padding: 1.5rem; background: rgba(239, 68, 68, 0.08); '
                'border: 1px solid rgba(239, 68, 68, 0.3); border-radius: 12px; margin-bottom: 1.5rem;">'
                '<div style="font-family: DM Sans, sans-serif; font-size: 1.25rem; font-weight: 700; color: #ef4444;">'
                'Delivery Failed</div>'
                '<div style="font-family: DM Sans, sans-serif; font-size: 0.9rem; color: #6b7280; margin-top: 0.5rem;">'
                'Please contact us for assistance.</div></div>'
            )
        else:
            display_status = 'pending' if status == 'allocated' else status
            status_index = TRACKING_STATUSES.index(display_status) if display_status in TRACKING_STATUSES else 0
            timeline_html = '<div class="tracking-timeline">'
            for i, s in enumerate(TRACKING_STATUSES):
                is_active = i <= status_index
                is_current = i == status_index
                active_class = 'active' if is_active else ''
                current_class = 'current' if is_current else ''
                line_class = 'active' if i < status_index else ''
                line_div = f'<div class="timeline-line {line_class}"></div>' if i > 0 else ''
                timeline_html += (
                    f'<div class="timeline-step">'
                    f'{line_div}'
                    f'<div class="timeline-dot {active_class} {current_class}"></div>'
                    f'<div class="timeline-label {active_class}">{STATUS_LABELS[s]}</div>'
                    f'</div>'
                )
            timeline_html += '</div>'

        st.markdown(timeline_html, unsafe_allow_html=True)

        # Order details card
        created_str = ''
        if order.get('created_at'):
            try:
                dt = datetime.fromisoformat(str(order['created_at']))
                created_str = dt.strftime('%d %b %Y, %I:%M %p')
            except (ValueError, TypeError):
                created_str = str(order['created_at'])

        destination = ''
        if order.get('suburb'):
            destination = order['suburb']
            if order.get('state'):
                destination += f", {order['state']}"
            if order.get('postcode'):
                destination += f" {order['postcode']}"

        service = order.get('service_level', 'standard').capitalize()
        parcels = order.get('parcels', 1)
        status_label = STATUS_LABELS.get('pending' if status == 'allocated' else status, status.replace('_', ' ').capitalize())
        result_class = 'tracking-failed' if status == 'failed' else ''

        eta_html = ''
        if order.get('eta'):
            eta_val = str(order['eta'])
            eta_html = (
                '<div>'
                '<div style="font-family: Space Mono, monospace; font-size: 0.7rem; color: #6b7280; text-transform: uppercase; letter-spacing: 1px;">ETA</div>'
                f'<div style="font-family: DM Sans, sans-serif; font-size: 1rem; color: #1a1a1a; font-weight: 600; margin-top: 0.25rem;">{eta_val}</div>'
                '</div>'
            )

        label_style = 'font-family: Space Mono, monospace; font-size: 0.7rem; color: #6b7280; text-transform: uppercase; letter-spacing: 1px;'
        value_style = 'font-family: DM Sans, sans-serif; font-size: 1rem; color: #1a1a1a; font-weight: 600; margin-top: 0.25rem;'

        details_html = (
            f'<div class="tracking-result {result_class}">'
            f'<div style="display: grid; grid-template-columns: 1fr 1fr; gap: 1.25rem;">'
            f'<div><div style="{label_style}">Status</div><div style="{value_style}">{status_label}</div></div>'
            #f'<div><div style="{label_style}">Service</div><div style="{value_style}">{service}</div></div>'
            f'<div><div style="{label_style}">Destination</div><div style="{value_style}">{destination or "N/A"}</div></div>'
            #f'<div><div style="{label_style}">Parcels</div><div style="{value_style}">{parcels}</div></div>'
            #f'<div><div style="{label_style}">Order Placed</div><div style="{value_style}">{created_str or "N/A"}</div></div>'
            f'{eta_html}'
            f'</div></div>'
        )

        st.markdown(details_html, unsafe_allow_html=True)


def render_login_page(dm, company_name):
    """Admin / Partner login form with tab switcher to registration."""

    if 'login_tab' not in st.session_state:
        st.session_state.login_tab = 'login'  # 'login' or 'register'

    tab = st.session_state.login_tab
    if os.environ.get("ALLOW_PARTNER_REGISTRATION", "true").lower() != "true":
        tab = "login"

    # ── Header ────────────────────────────────────────────────────────────────
    icon = '🔐' if tab == 'login' else '🤝'
    title = 'Sign In' if tab == 'login' else 'Partner Registration'
    st.markdown(f"""
    <div style="text-align: center; padding: 2rem 0 1rem;">
        <div style="font-size: 2.5rem;">{icon}</div>
        <div style="font-family: 'DM Sans', sans-serif; font-size: 1.5rem; font-weight: 700; color: #1a1a1a; margin-top: 0.5rem;">
            {title}
        </div>
        <div style="font-family: 'Space Mono', monospace; font-size: 0.8rem; color: #6b7280; margin-top: 0.25rem;">
            {company_name}
        </div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    col_pad_l, col_form, col_pad_r = st.columns([1, 1.5, 1])
    with col_form:

        if tab == 'login':
            if st.session_state.pop('password_reset_done', False):
                st.success('Password updated. Sign in with the username in your email and your new password.')
            # ── Login form ────────────────────────────────────────────────────
            with st.form("login_form"):
                username = st.text_input("Username")
                password = st.text_input("Password", type="password")
                submitted = st.form_submit_button("Sign In", use_container_width=True, type="primary")

                if submitted:
                    if not username or not password:
                        st.error("Please enter both username and password.")
                    else:
                        result = dm.authenticate(username, password)
                        if result:
                            token = result['token'] if isinstance(result, dict) else result
                            role  = result.get('role', 'admin') if isinstance(result, dict) else 'admin'
                            st.session_state.authenticated = True
                            st.session_state.show_login    = False
                            st.session_state.session_token = token
                            st.session_state.user_role     = role
                            st.query_params['token'] = token
                            st.rerun()
                        else:
                            st.error("Invalid username or password.")

            if st.button("Forgot password?", use_container_width=True):
                st.query_params['portal'] = 'recovery'
                st.rerun()
            if os.environ.get("ALLOW_PARTNER_REGISTRATION", "true").lower() == "true" and st.button("Create a partner account →", use_container_width=True):
                st.session_state.login_tab = 'register'
                st.rerun()

        else:
            # ── Registration form ─────────────────────────────────────────────
            with st.form("register_form"):
                company_input = st.text_input("Company Name")
                username      = st.text_input("Username")
                password      = st.text_input("Password", type="password")
                confirm       = st.text_input("Confirm Password", type="password")
                submitted     = st.form_submit_button("Create Account", use_container_width=True, type="primary")

                if submitted:
                    if not company_input.strip():
                        st.error("Please enter your company name.")
                    elif not username or len(username.strip()) < 3:
                        st.error("Username must be at least 3 characters.")
                    elif not password or len(password) < 8:
                        st.error("Password must be at least 8 characters.")
                    elif password != confirm:
                        st.error("Passwords do not match.")
                    else:
                        result = dm.create_client(username.strip(), password, company_input.strip())
                        if result['success']:
                            token = result['token']
                            st.session_state.authenticated = True
                            st.session_state.show_login    = False
                            st.session_state.session_token = token
                            st.session_state.user_role     = 'client'
                            st.query_params['token'] = token
                            st.rerun()
                        else:
                            st.error(result.get('error', 'Registration failed.'))

            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("← Back to Sign In", use_container_width=True):
                st.session_state.login_tab = 'login'
                st.rerun()

        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("Back to Tracking", use_container_width=True):
            st.query_params.pop("portal", None)
            st.session_state.login_tab = 'login'
            st.session_state.show_login = False
            st.rerun()


def render_first_run_setup(dm):
    """First-run setup protected by a deployment-specific secret."""
    expected_token = os.environ.get("ADMIN_SETUP_TOKEN", "")
    if not expected_token:
        st.info("Administrator setup is awaiting configuration.")
        return

    st.markdown("""
    <div style="text-align: center; padding: 2rem 0 1rem;">
        <div style="font-size: 2.5rem;">🚀</div>
        <div style="font-family: 'DM Sans', sans-serif; font-size: 1.75rem; font-weight: 700; color: #1a1a1a; margin-top: 0.5rem;">
            Welcome! Let's set up your admin account
        </div>
        <div style="font-family: 'DM Sans', sans-serif; font-size: 0.95rem; color: #6b7280; margin-top: 0.5rem;">
            This account will be used to access the admin dashboard.
        </div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    col_pad_l, col_form, col_pad_r = st.columns([1, 1.5, 1])
    with col_form:
        with st.form("setup_form"):
            setup_token = st.text_input("Setup code", type="password")
            username = st.text_input("Username")
            password = st.text_input("Password", type="password")
            confirm = st.text_input("Confirm Password", type="password")
            submitted = st.form_submit_button("Create Admin Account", use_container_width=True, type="primary")

            if submitted:
                if not secrets.compare_digest(setup_token, expected_token):
                    st.error("Invalid setup code.")
                elif dm.admin_exists():
                    st.error("An administrator already exists. Reload to sign in.")
                elif not username or len(username) < 3:
                    st.error("Username must be at least 3 characters.")
                elif not password or len(password) < 8:
                    st.error("Password must be at least 8 characters.")
                elif password != confirm:
                    st.error("Passwords do not match.")
                else:
                    result = dm.create_admin(username, password)
                    if result['success']:
                        token = result.get('token')
                        st.session_state.authenticated = True
                        st.session_state.show_login = False
                        st.session_state.session_token = token
                        st.session_state.user_role = 'admin'
                        if token:
                            st.query_params['token'] = token
                        st.rerun()
                    else:
                        st.error(result.get('error', 'Failed to create account.'))
