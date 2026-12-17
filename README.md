# Linux Diagnostics Controller (AODv2)

Real-time monitoring and automated diagnostics collection system for Linux environments using eBPF tools to detect anomalies and collect diagnostic data.

## 🎯 Key Features

- **Real-time Anomaly Detection**: Sub-second detection of latency spikes and error patterns
- **Automated Diagnostics**: Instant collection of relevant system data when anomalies occur
- **Low Overhead Monitoring**: eBPF-based tools with minimal performance impact
- **Configurable Thresholds**: Customizable detection parameters for different environments
- **Intelligent Cleanup**: Automatic disk space management

## 🚀 How to Run

### Prerequisites
- Linux kernel 5.15+ with eBPF support (6.8+ required for future eBPF scripts)
- Python 3.10+
- Root access for eBPF program loading

### Clone and Run
```bash
# Check Python version (requires 3.10+)
python3 --version

# Clone repository
git clone https://github.com/Azure/AODv2.git
cd AODv2

# Install dependencies. The daemon runs as root, so install them system-wide:
sudo apt install python3-numpy python3-yaml python3-zstandard     # Ubuntu, Debian
sudo dnf install python3-numpy python3-pyyaml python3-zstandard   # RHEL, Fedora

# Run the application
sudo python3 src/Controller.py 

# With debug logging
sudo AOD_LOG_LEVEL=DEBUG python3 src/Controller.py 

# With minimal overhead
sudo python3 -O src/Controller.py 
```

### Stop the Application
```bash
# Graceful shutdown with Ctrl+C
Ctrl+C
```

## ☁️ Upload to Azure Storage (optional)

AODv2 can upload each diagnostic package to a blob container in your own Azure
subscription. Hosts sign in with their Azure managed identity, so no keys are
stored on them, and no extra Python packages are needed. Upload is off by
default.

> **Privacy:** packages contain kernel messages, mount details, SMB statistics,
> and recent `journalctl` and `/var/log/syslog` output from every service on the
> host. Nothing is redacted yet, so anything an application writes to its logs,
> including secrets, is uploaded too.

**1. Create the storage and grant your VMs access.** Needs Owner or User Access
Administrator on the resource group.

```bash
# The VM's system-assigned identity. If this prints nothing, turn one on first:
#   az vm identity assign -g <vm-rg> -n <vm-name>
PRINCIPAL_ID=$(az vm show -g <vm-rg> -n <vm-name> --query identity.principalId -o tsv)

az deployment group create -g <rg> -f infra/main.bicep \
  -p uploaderPrincipalIds="[\"$PRINCIPAL_ID\"]" --query properties.outputs
```

[infra/main.bicep](infra/main.bicep) creates a storage account with key access
turned off, a private container, a rule that deletes packages after 30 days, and
the sweeper that keeps the container under a size budget (see
[Cost and limits](#cost-and-limits)). Each VM can write packages but cannot read,
list or delete any. To add VMs later, re-run it with all their principal IDs.

- **One identity for many VMs:** attach a user-assigned identity to each VM
  (`az vm identity assign -g <vm-rg> -n <vm-name> --identities <identity-id>`),
  pass its principal ID instead, and set `client_id` in step 3.
- **Azure Arc-enabled servers:** pass the principal ID from
  `az connectedmachine show -g <rg> -n <machine> --query identity.principalId -o tsv`.

**2. Publish the sweeper code** to the function app named in the `sweeperName`
output. Contributor on the resource group is enough. Skip this step if you
deployed with `quotaGb=0`, which leaves the sweeper out.

```bash
cd infra/sweeper
python3 -m zipfile -c /tmp/sweeper.zip function_app.py sweeper.py host.json requirements.txt
az functionapp deployment source config-zip -g <rg> -n <sweeperName> \
  --src /tmp/sweeper.zip --build-remote true
```

**3. Turn upload on** in `config/config.yaml` with the deployment outputs, then
restart the daemon:

```yaml
upload:
  enabled: true
  account_url: https://<account>.blob.core.windows.net/
  container: aod-diagnostics
  client_id: null      # client ID of a user-assigned identity, if you use one
```

- Packages, including those already on disk, are uploaded to
  `aodv2/v1/<hostname>/<YYYY-MM-DD>/<HHMMSS>Z-<anomaly>-<id>.tar.zst`, up to 12
  an hour (see [Cost and limits](#cost-and-limits)).
- Packages larger than `max_package_size_mb` (default 64) are not uploaded; they
  stay on local disk.
- Collection never waits on upload, and failed uploads are retried
  automatically.

### Checking it works

Each uploaded package gets an `.uploaded` file next to it in
`/var/log/aod/batches/`. The daemon logs `Uploaded <blob>` for each one (except
when run with `python3 -O`), and logs each distinct problem once as
`Upload failed`:

| Message contains | Cause |
|---|---|
| `HTTP 403 AuthorizationPermissionMismatch` | The identity has no access to this container. A new role assignment can take a few minutes to apply; otherwise check `container` and re-run step 1 with the right principal ID. |
| `Identity not found` | The VM has no managed identity, or `client_id` is wrong or not attached to this VM |
| `cannot reach 169.254.169.254` | The machine isn't an Azure VM |
| `cannot reach <account>.blob...` | `account_url` is wrong, or the network blocks it |

To download the packages you need Storage Blob Data Reader on the container. An
admin (Owner or User Access Administrator) can grant it:

```bash
az role assignment create --assignee <user-or-group> --role "Storage Blob Data Reader" \
  --scope "$(az storage account show -g <rg> -n <account> --query id -o tsv)/blobServices/default/containers/aod-diagnostics"
```

Then:

```bash
mkdir -p aod-packages
az storage blob download-batch --auth-mode login --account-name <account> \
  -s aod-diagnostics -d ./aod-packages
```

### Cost and limits

Azure bills each upload and each GB stored. Packages are about 5 KB, so the
number of uploads matters most.

- **Uploads per host:** at most 12 an hour, failed ones included, which is about
  $0.05 per host per month at most. Packages over the limit are uploaded in a
  later hour. If a host keeps collecting faster than that for days, local
  cleanup can delete its oldest waiting packages first.
- **Container size:** once a day the sweeper checks the container. If packages,
  including old versions, use over 90% of the budget, it deletes the oldest until
  usage is under 70%. It never deletes packages less than 24 hours old, so the
  evidence of an ongoing incident is kept even if that means going over budget.
  Each run writes `sweeper-status.json` to the container; an old `swept_at` or an
  `error` field means it is failing.
- **The budget is shared:** a host that uploads far more than the others,
  including a compromised one, can push their older packages out.

| Limit | Default | At deploy time | Later |
|---|---|---|---|
| Uploads per host per hour | 12 | — | `upload.max_uploads_per_hour` in each host's `config.yaml` |
| Container budget | 50 GB | `quotaGb` | Sweeper app setting `AOD_QUOTA_BYTES` (bytes) |
| Protect packages younger than | 24 hours | `protectHours` | `AOD_MIN_AGE_HOURS` |
| When the sweeper runs (UTC) | daily at 03:00 | `sweepSchedule` | `AOD_SWEEP_SCHEDULE` |
| Delete packages after | 30 days | `retentionDays` | Re-run the deployment |

Sweeper settings take effect without republishing. For example, a 100 GB budget
checked at 01:30 UTC (the schedule is `second minute hour day month weekday`):

```bash
az functionapp config appsettings set -g <rg> -n <sweeperName> --settings \
  AOD_QUOTA_BYTES=$((100 * 1024 * 1024 * 1024)) AOD_SWEEP_SCHEDULE="0 30 1 * * *"
```

## 📚 Documentation

For comprehensive documentation, see the [docs/](docs/) directory:

- **[Architecture Guide](docs/ARCHITECTURE.md)** - System architecture and design
- **[Configuration Guide](docs/CONFIGURATION.md)** - Configuration options and examples
- **[API Reference](docs/API_REFERENCE.md)** - Complete API documentation for all classes and functions
- **[Usage Guide](USAGE.md)** - Advanced usage and monitoring tools

## 🏗️ System Architecture

AODv2 implements a multi-threaded architecture with five core components operating in a coordinated producer-consumer model:

### Core Components

- **Controller**: Main orchestrator managing all components, handles process lifecycle, thread supervision with automatic restart capabilities, and graceful shutdown coordination
- **EventDispatcher**: Collects events from eBPF programs via shared memory ring buffer, converts C structs to NumPy arrays, and queues events for analysis
- **AnomalyWatcher**: Analyzes event batches using pluggable handlers, detects anomalies based on configurable thresholds, and triggers diagnostic collection
- **LogCollector**: Executes diagnostic collection actions using async semaphore-bounded tasks, compresses logs with zstd, and organizes output by timestamp
- **SpaceWatcher**: Monitors disk usage autonomously, performs size-based and age-based cleanup to prevent disk space exhaustion
- **Uploader** (optional): Uploads completed packages to a customer-owned Azure blob container using the VM's managed identity

### Communication Flow

```
eBPF Programs → Shared Memory → EventDispatcher → eventQueue → AnomalyWatcher → anomalyActionQueue → LogCollector
```

**Inter-component Communication:**
- **Event Queue**: Thread-safe queue carrying monitoring events (NumPy arrays) from EventDispatcher to AnomalyWatcher
- **Anomaly Action Queue**: Task queue carrying anomaly actions from AnomalyWatcher to LogCollector
- **Shared Memory**: Ring buffer for lock-free communication between eBPF and Python processes

### Processing Model

**Event Processing:**
1. eBPF programs capture SMB events and write to shared memory ring buffer
2. EventDispatcher polls ring buffer, batches events for efficiency 
3. AnomalyWatcher processes events in configurable intervals with specialized handlers
4. Detected anomalies trigger LogCollector to execute QuickActions asynchronously
5. SpaceWatcher maintains disk space by cleaning old logs based on size/age thresholds

**Fault Tolerance:**
- Thread supervision with automatic restart on component failures
- Graceful shutdown with proper resource cleanup
- No event loss through ring buffer design and batch processing

For detailed architecture information, see the [Architecture Guide](docs/ARCHITECTURE.md).

## 📁 Project Structure

```
linux_diagnostics/
├── src/                          # Core application source code
│   ├── Controller.py             # Main service controller and orchestrator
│   ├── AnomalyWatcher.py         # Anomaly detection engine
│   ├── EventDispatcher.py        # Event routing from eBPF to Python
│   ├── LogCollector.py           # Diagnostic data collection and compression
│   ├── SpaceWatcher.py           # Disk usage monitoring and cleanup
│   ├── Uploader.py               # Optional upload of packages to Azure Storage
│   ├── ConfigManager.py          # Configuration loading and validation
│   ├── shared_data.py            # Shared constants (e.g., SMB commands, error codes)
│   ├── base/                     # Abstract base classes for core components
│   │   ├── AnomalyHandlerBase.py # Interface for anomaly handlers
│   │   └── QuickAction.py        # Interface for diagnostic actions
│   ├── handlers/                 # Concrete implementations of handlers and actions
│   │   ├── latency_anomaly_handler.py    # Logic for latency anomaly detection
│   │   ├── error_anomaly_handler.py      # Logic for error anomaly detection
│   │   └── ...                   # Implementations of all QuickActions
│   ├── utils/                    # Utility modules and helper functions
│   │   ├── anomaly_type.py       # Enum for anomaly types
│   │   └── config_schema.py      # Dataclasses for configuration schema
│   └── bin/                      # Compiled eBPF binaries
│       └── smbsloweraod          # eBPF tool for monitoring SMB latency
├── config/                       # Configuration files
│   └── config.yaml               # Main configuration file (user-editable)
├── infra/                        # Azure resources for the optional upload
│   ├── main.bicep                # Storage account, container, retention, uploader access, sweeper
│   └── sweeper/                  # Daily function that keeps the container under its size budget
├── packages/                     # Package building scripts (DEB and RPM)
├── tests/                        # Test suite for the application
│   ├── test_controller.py        # Unit tests for the Controller
│   └── ...                       # Other unit and integration tests
├── linux_diagnostics.service     # Systemd service definition file
├── Makefile                      # Build automation for packages and code quality
├── pyproject.toml                # Python project configuration (PEP 621)
├── USAGE.md                      # Detailed usage and configuration guide
└── README.md                     # This file (overview and architecture)
```





