# Member Authentication Presentation

Design reference: https://github.com/katavii/animated-login

Inspected snapshot: `62f0b80c7694c3dfe07b39c7a85bdd832ff4bb15`.

The public member pages use an independently implemented Jinja/CSS/JavaScript
presentation inspired by the reference's split layout and geometric character
interactions. No React, Ant Design, GSAP, mock authentication, third-party login,
or access-token storage from the reference is included.

The existing authentication endpoints, CSRF transport, email verification,
registration availability, invitation checks, and session-bound reset grant
remain authoritative. The animation observes focus and input type, never field
values. Reduced motion, hidden tabs, page hide, and touch input are respected.

Registration-disabled pages retain HTTP 503 and do not render an actionable
application form. Test-only visual previews use CSP to prohibit API requests
and form submissions; they are not authentication routes.
