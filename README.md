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
- Python 3.9+
- Root access for eBPF program loading

### Clone and Run
```bash
# Check Python version (requires 3.9+)
python3 --version

# Clone repository
git clone <repository-url>
cd linux_diagnostics

# Install dependencies
pip3 install -r requirements.txt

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
subscription. Hosts sign in with their managed identity, so no keys or secrets
are stored on them. Uploads use plain HTTPS from the Python standard library,
so no Azure SDK is needed on the host. Upload is off by default.

**1. Create the storage and grant your VMs write access.** Granting the role
needs Owner or User Access Administrator on the resource group.

```bash
# Turns on the VM's system-assigned identity if needed and prints its principal ID
PRINCIPAL_ID=$(az vm identity assign -g <vm-rg> -n <vm-name> --query systemAssignedIdentity -o tsv)

az deployment group create -g <rg> -f infra/main.bicep \
  -p uploaderPrincipalIds="[\"$PRINCIPAL_ID\"]" retentionDays=30 quotaGb=50 \
  --query properties.outputs
```

[infra/main.bicep](infra/main.bicep) creates a storage account with key access
disabled, a private container, and a rule that deletes packages after
`retentionDays`. It grants each VM Storage Blob Data Contributor on the
container, with a condition that only allows writing blobs, so a VM cannot read,
list or delete any package. Blob versioning is on, so if a package is ever
overwritten the original is kept. To add VMs later, re-run it with all their
principal IDs.

It also creates the sweeper, a function app that keeps the container under
`quotaGb` (see [Cost](#cost)). Set `quotaGb=0` to leave it out.

For an Azure Arc-enabled server, use the principal ID from
`az connectedmachine show -g <rg> -n <machine> --query identity.principalId -o tsv`.
The daemon detects Arc from the `IDENTITY_ENDPOINT` and `IMDS_ENDPOINT`
environment variables, the same way the Azure SDK does.

**2. Publish the sweeper code** to the function app named in the `sweeperName`
output. Contributor on the resource group is enough:

```bash
cd infra/sweeper && zip /tmp/sweeper.zip function_app.py sweeper.py host.json requirements.txt && cd -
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
  client_id: null      # set when using a user-assigned identity
```

Packages are uploaded within `interval_sec` to
`aodv2/v1/<hostname>/<YYYY-MM-DD>/<HHMMSS>Z-<anomaly>-<id>.tar.zst`, including
packages already on disk when upload is turned on. Each uploaded package gets an
`.uploaded` marker next to it, and uploaded packages are the first deleted when
local space runs low. A package larger than `max_package_size_mb` (default 64)
is not uploaded; it stays on local disk and a warning is logged. Failures, such
as a role assignment that is still propagating, are logged once and retried on
the next interval. Collection never waits on upload.

To read the packages, use an account that has Storage Blob Data Reader:

```bash
az storage blob download-batch --auth-mode login --account-name <account> \
  -s aod-diagnostics -d ./aod-packages
```

### Cost

Azure charges for each upload request ($0.055 per 10,000 in Central India) and
for the space used ($0.02 per GB per month). Packages are about 5 KB, so the
number of uploads matters far more than their size. Two limits keep the bill
bounded:

- **Uploads per host:** `max_uploads_per_hour` (default 12) caps the requests a
  host sends in any rolling hour, failed ones included. Packages beyond that
  stay on local disk and are uploaded in a later hour, oldest first. The worst
  case is about $0.05 per host per month. If a host keeps collecting faster
  than this for days, local cleanup can delete its oldest waiting packages
  before they are uploaded.
- **Container size:** once a day (03:00 UTC by default) the sweeper adds up
  what the packages use, including old versions, and if that is over 90% of
  `quotaGb` it deletes the oldest packages until usage is under 70%. It never
  deletes packages younger than `protectHours` (default 24), so the evidence of
  an ongoing incident is kept even if that means going over budget. Because it
  runs once a day, usage can also pass the budget between runs if more than 10%
  of `quotaGb` is uploaded in a day. Each run's result, including
  `over_budget`, is written to `sweeper-status.json` in the container; a stale
  `swept_at` or an `error` field means runs are failing. Daily runs fit well
  within the Flex Consumption plan's monthly free grant.

The budget is shared by every host. A host that uploads far more than the
others can push their older packages out. That includes a compromised host
writing junk, because the upload limit is enforced on the host itself.

**Changing the limits.** All of them are settings:

| Limit | Default | Set at deploy time | Change later |
|---|---|---|---|
| Uploads per host per hour | 12 | — | `upload.max_uploads_per_hour` in each host's `config.yaml`, then restart the daemon |
| Container budget | 50 GB | `quotaGb` | App setting `AOD_QUOTA_BYTES` (in bytes) |
| Protection for recent packages | 24 hours | `protectHours` | App setting `AOD_MIN_AGE_HOURS` |
| When the sweeper runs (UTC) | `0 0 3 * * *`, daily at 03:00 | `sweepSchedule` | App setting `AOD_SWEEP_SCHEDULE` |
| Retention | 30 days | `retentionDays` | Re-run the deployment |

The sweeper's app settings need only Contributor, and take effect without
republishing the code. For example, a 100 GB budget swept at 01:30 UTC:

```bash
az functionapp config appsettings set -g <rg> -n <sweeperName> --settings \
  AOD_QUOTA_BYTES=$((100 * 1024 * 1024 * 1024)) AOD_SWEEP_SCHEDULE="0 30 1 * * *"
```

The schedule has six fields: `{second} {minute} {hour} {day} {month}
{day-of-week}`. For example, `0 0 */6 * * *` runs every 6 hours.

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





