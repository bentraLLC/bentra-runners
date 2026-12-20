"""Infrastructure steps: ``infrastructure: validate | plan | apply`` in workflow.yml, and the
steps Bentra sends for an operation started on a Stack.

    engines.py      the exact OpenTofu / Terraform release, downloaded, verified and cached
    signature.py    the release checksum file's signature, against the keys in keys/
    backend.py      backend_override.tf.json from the job's ``stack.backend``
    variables.py    the stack's variables: tfvars file, TF_VAR_* and plain environment
    identity.py     signing in to a cloud with a Bentra-issued token, kept fresh while it runs
    process.py      running the engine: output to the step log, SIGINT before SIGKILL
    plan_bundle.py  the saved plan Bentra keeps between plan and apply, and its summary
    inventory.py    what the state holds after an apply (never values of sensitive outputs)
    api.py          the Bentra calls (plan upload, changes, plan download, inventory, token)
    spec.py         reading and checking the step's ``infrastructure`` value
    step.py         InfrastructureSteps: one job's infrastructure steps

Wire contract: "Stack runs" in Bentra's docs/RUNNER_PROTOCOL.md. Operator documentation:
docs/infrastructure-steps.md and docs/cloud-authentication.md.
"""
