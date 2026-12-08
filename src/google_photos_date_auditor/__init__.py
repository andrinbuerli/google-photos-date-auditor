"""Example package. Replace the contents with real code."""


def greet(name: str) -> str:
    """Return a greeting for the given name.

    Args:
        name: Name of the person to greet. Must not be empty.

    Returns:
        A greeting of the form "Hello, <name>!".

    Raises:
        ValueError: If name is empty.
    """
    if not name:
        raise ValueError("name must not be empty")
    return f"Hello, {name}!"
