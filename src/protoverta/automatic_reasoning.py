"""What the ``auto`` reasoning setting means for a pair of protocols."""


def automatic_route_reasoning(client: str, upstream: str) -> tuple[str, bool, str]:
    """Return ``(upstream_reasoning, public_reasoning, reasoning_output)`` for ``auto``.

    A request to turn reasoning off is not portable: some models refuse it, others
    ignore it. ``auto`` leaves the provider's default in place. On translated routes
    it drops reasoning the client cannot represent; between Chat and Responses,
    unsigned reasoning text is passed on. Choose ``disabled`` to ask for less
    reasoning.
    """
    protocols = {"chat", "messages", "responses"}
    if client not in protocols or upstream not in protocols:
        raise ValueError("Automatic reasoning requires a supported protocol pair")
    if client == upstream:
        return "provider_default", False, "reject"
    return "provider_default", {client, upstream} == {"chat", "responses"}, "omit"
