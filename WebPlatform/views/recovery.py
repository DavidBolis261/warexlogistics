import streamlit as st
from data.recovery import configured, request_code, reset_password


def sign_in():
    st.query_params['portal'] = 'partner'
    st.session_state.login_tab = 'login'
    st.session_state.show_login = True
    st.rerun()


def render(dm):
    with st.columns([1, 2, 1])[1]:
        st.subheader('Reset administrator password')
        st.write('We’ll send your username and a one-time code to the administrator email on file.')
        ready = configured()
        if not ready:
            st.warning('Administrator email recovery is currently unavailable.')
        if st.button('Email reset code', disabled=not ready, use_container_width=True):
            if request_code(dm):
                st.success('Check your inbox and junk folder. Use the email from the last 15 minutes. Requesting it again during that time keeps the same code valid.')
            else:
                st.error('Could not send the reset email. Check the administrator and email settings.')
        with st.form('admin_reset', clear_on_submit=True):
            code = st.text_input('Code from your email', type='password', max_chars=32)
            password = st.text_input('New password (12 or more characters)', type='password', max_chars=256)
            confirm = st.text_input('Repeat new password', type='password', max_chars=256)
            if st.form_submit_button('Reset password', type='primary', disabled=not ready, use_container_width=True):
                if len(password) < 12 or password != confirm:
                    st.error('Use at least 12 characters and enter the same password twice.')
                elif reset_password(dm, code, password):
                    st.session_state.password_reset_done = True
                    sign_in()
                else:
                    st.error('Invalid or expired code. Check the latest email or request a new code after 15 minutes.')
        if st.button('Back to sign in', use_container_width=True):
            sign_in()
        st.caption('Partner and driver accounts are managed by dispatch.')
