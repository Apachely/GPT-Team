# Agent Registration Switch

The public agent registration gate is configurable under Admin Settings / Business Rules.
The persisted `agent_registration_enabled` setting overrides the existing environment default.
With no persisted override, the current deployment behavior is unchanged.

Closing the gate blocks new registration-page, registration-code and registration-submit requests.
Existing agent login, password recovery, orders and application review remain available.
The gate does not change the browser task engine or its network proxy configuration.
