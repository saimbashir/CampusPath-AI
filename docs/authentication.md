# Authentication

Registration validates identity, password length/matching and unique email/university ID, then sends an eight-digit email code. A user account is created only after the code is entered successfully; codes expire after 15 minutes and allow five attempts. Resends are rate-limited. Faculty invitations are checked at signup and consumed only after email verification, so an unverified request does not use an invite. Student profile fields live in `User.profile`; separate StudentProfile/TeacherProfile tables are not implemented.

Registration and password recovery require an SMTP sender. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM` in the deployment environment. Delivery uses STARTTLS. Verification codes are keyed with `EMAIL_VERIFICATION_PEPPER`; `SMTP_PASSWORD` is used as the key when no separate pepper is set. Without mail delivery and a stable secret key, registration returns a configuration error and does not create an account. Keep these credentials out of source control.

Login uses Argon2 verification and a dummy hash for nonexistent accounts. It sets an opaque HttpOnly cookie and returns a session-bound CSRF token to the current browser. Every authenticated mutation checks that token. `/api/auth/me` returns only the authenticated account.

Forgot-password creates a short-lived digest-only token and sends it through configured STARTTLS SMTP. Token reset uses an atomic conditional claim and is single use, changes the password and revokes existing sessions. Production concurrency and real email delivery still require environment testing. Email delivery is configuration-dependent and untested against a live SMTP server.

Admin bootstrap and invitation generation are local password-protected commands. Invite plaintext is displayed once for private delivery, not placed in an API response or persisted. Revocation is available in the admin UI. Rotation means revoking and issuing a replacement. CLI execution logs/terminal recordings must be excluded from credential capture by the deployment operator.
