// Storage for AODv2 auto-upload, deployed into your own subscription.
//
//   az deployment group create -g <rg> -f infra/main.bicep \
//     -p uploaderPrincipalIds='["<vm-identity-principal-id>"]'
//
// Then publish the sweeper code to the function app named in the outputs (see
// README.md). Granting roles needs Owner or User Access Administrator on the
// resource group.

@description('Location for all resources.')
param location string = resourceGroup().location

@description('Globally unique storage account name.')
param storageAccountName string = 'aoddiag${uniqueString(resourceGroup().id)}'

@description('Container that receives diagnostic packages.')
param containerName string = 'aod-diagnostics'

@description('Delete packages this many days after they are uploaded.')
param retentionDays int = 30

@description('Principal IDs of the managed identities allowed to upload.')
param uploaderPrincipalIds array = []

@description('Size budget for the container in GB. When the sweeper runs and packages use more than 90% of it, it deletes the oldest down to 70%. 0 = no sweeper.')
param quotaGb int = 50

@description('The sweeper never deletes packages younger than this many hours, even if that leaves the container over budget.')
param protectHours int = 24

@description('When the sweeper runs, in UTC, as {second} {minute} {hour} {day} {month} {day-of-week}. Default: daily at 03:00.')
param sweepSchedule string = '0 0 3 * * *'

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false // Entra ID only: no account keys to leak
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    // Hosts can overwrite blobs (see uploaderAssignments), so keep the original
    // as a version that they cannot delete. The sweeper deletes versions too.
    isVersioningEnabled: true
  }
}

resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: containerName
  properties: {
    publicAccess: 'None'
  }
}

resource retention 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'delete-old-packages'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: ['${containerName}/']
            }
            actions: {
              baseBlob: {
                delete: {
                  daysAfterModificationGreaterThan: retentionDays
                }
              }
              version: {
                delete: {
                  daysAfterCreationGreaterThan: retentionDays
                }
              }
            }
          }
        }
      ]
    }
  }
}

// Storage Blob Data Contributor on the container, narrowed by a condition to
// creating and writing blobs. Hosts cannot read, list or delete, so one host
// cannot see or directly erase another host's packages. A condition is used
// instead of a custom role because tenants have a cap on custom roles.
// blobs/write also allows overwriting; versioning keeps the original. The
// budget is shared, though: a host that fills it, for example a compromised one
// writing junk, makes the sweeper delete other hosts' older packages.
var storageBlobDataContributor = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var writeOnlyCondition = '((ActionMatches{\'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write\'}) OR (ActionMatches{\'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action\'}))'

resource uploaderAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for principalId in uploaderPrincipalIds: {
    name: guid(container.id, principalId, 'aodv2-uploader')
    scope: container
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataContributor)
      principalId: principalId
      principalType: 'ServicePrincipal'
      condition: writeOnlyCondition
      conditionVersion: '2.0'
    }
  }
]

// Sweeper: lifecycle rules can only delete by age, so a scheduled function
// enforces quotaGb (see sweeper/sweeper.py). Flex Consumption lets it use its
// managed identity for its own storage and code, so account keys stay off,
// and a daily run stays well within the plan's monthly free grant.
var deploySweeper = quotaGb > 0
var sweeperName = 'aod-sweeper-${uniqueString(resourceGroup().id, storageAccountName)}'
var sweeperCodeContainer = 'sweeper-code'
var storageBlobDataOwner = 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'

resource sweeperCode 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = if (deploySweeper) {
  parent: blobService
  name: sweeperCodeContainer
  properties: {
    publicAccess: 'None'
  }
}

resource sweeperPlan 'Microsoft.Web/serverfarms@2024-04-01' = if (deploySweeper) {
  name: sweeperName
  location: location
  kind: 'functionapp'
  sku: {
    tier: 'FlexConsumption'
    name: 'FC1'
  }
  properties: {
    reserved: true
  }
}

resource sweeper 'Microsoft.Web/sites@2024-04-01' = if (deploySweeper) {
  name: sweeperName
  location: location
  kind: 'functionapp,linux'
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    serverFarmId: sweeperPlan.id
    httpsOnly: true
    siteConfig: {
      minTlsVersion: '1.2'
      appSettings: [
        { name: 'AzureWebJobsStorage__accountName', value: storage.name }
        { name: 'AOD_ACCOUNT_URL', value: storage.properties.primaryEndpoints.blob }
        { name: 'AOD_CONTAINER', value: containerName }
        { name: 'AOD_QUOTA_BYTES', value: string(quotaGb * 1024 * 1024 * 1024) }
        { name: 'AOD_MIN_AGE_HOURS', value: string(protectHours) }
        { name: 'AOD_SWEEP_SCHEDULE', value: sweepSchedule }
      ]
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}${sweeperCodeContainer}'
          authentication: {
            type: 'SystemAssignedIdentity'
          }
        }
      }
      scaleAndConcurrency: {
        maximumInstanceCount: 40
        instanceMemoryMB: 512
      }
      runtime: {
        name: 'python'
        version: '3.12'
      }
    }
  }
}

// Account scope: the functions host keeps its own state in this account, and
// deleting old versions needs more than Storage Blob Data Contributor.
resource sweeperAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deploySweeper) {
  name: guid(storage.id, sweeperName, 'aodv2-sweeper')
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataOwner)
    principalId: sweeper!.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

@description('Function app to publish infra/sweeper to. Empty when quotaGb is 0.')
output sweeperName string = deploySweeper ? sweeper.name : ''

@description('Value for upload.account_url in config.yaml.')
output accountUrl string = storage.properties.primaryEndpoints.blob

@description('Value for upload.container in config.yaml.')
output container string = containerName
