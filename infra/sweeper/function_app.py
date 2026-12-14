"""Azure Functions entry point for the AODv2 storage sweeper. See sweeper.py."""

import os

import azure.functions as func
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import ContainerClient

import sweeper

app = func.FunctionApp()


# The schedule comes from the AOD_SWEEP_SCHEDULE app setting (UTC), so it can be
# changed without republishing the code.
@app.timer_trigger(schedule="%AOD_SWEEP_SCHEDULE%", arg_name="timer", run_on_startup=False)
def sweep_container(timer: func.TimerRequest) -> None:
    container = ContainerClient(
        os.environ["AOD_ACCOUNT_URL"],
        os.environ["AOD_CONTAINER"],
        credential=ManagedIdentityCredential(),
    )
    sweeper.sweep(
        container,
        quota_bytes=int(os.environ["AOD_QUOTA_BYTES"]),
        min_age_hours=float(os.environ.get("AOD_MIN_AGE_HOURS", "24")),
    )
