"""Shared tool parameter types. Their descriptions land in each tool's JSON schema, which is
all a model sees of a parameter: units and valid ranges must be spelled out here."""

from typing import Annotated

from pydantic import Field

Service = Annotated[str, Field(description="Service name, exactly as list_services returns it")]
SinceMinutes = Annotated[int, Field(description="How far back to look, in MINUTES (1-1440)")]
Window = Annotated[
    str, Field(description="Rate window as a duration string such as '1m', '5m' or '1h'")
]
Limit = Annotated[int, Field(description="Maximum number of results to return")]
