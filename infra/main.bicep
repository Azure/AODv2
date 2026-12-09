// Storage for AODv2 auto-upload, deployed into your own subscription.
//
//   az deployment group create -g <rg> -f infra/main.bicep \
//     -p uploaderPrincipalIds='["<vm-identity-principal-id>"]'
//
// Granting the role needs Owner or User Access Administrator on the resource
// group. Without it, deploy with no principal IDs and have an admin re-run the
// deployment with them later.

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
    // Hosts can overwrite blobs (see uploaderRole), so keep the original as a
    // version that they cannot delete.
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

// The built-in Storage Blob Data Contributor role can also read and delete.
// Hosts only need to create blobs, so with this role one host cannot read or
// delete another host's packages. Block uploads need blobs/write, which also
// allows overwriting; versioning on the blob service keeps the original.
resource uploaderRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (!empty(uploaderPrincipalIds)) {
  name: guid(resourceGroup().id, storageAccountName, 'aodv2-uploader')
  properties: {
    roleName: 'AODv2 Diagnostic Uploader (${storageAccountName})'
    description: 'Create blobs in the AODv2 diagnostics container. No read or delete.'
    type: 'CustomRole'
    assignableScopes: [
      resourceGroup().id
    ]
    permissions: [
      {
        actions: []
        notActions: []
        dataActions: [
          'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write'
          'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action'
        ]
        notDataActions: []
      }
    ]
  }
}

resource uploaderAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for principalId in uploaderPrincipalIds: {
    name: guid(container.id, principalId, 'aodv2-uploader')
    scope: container
    properties: {
      roleDefinitionId: uploaderRole.id
      principalId: principalId
      principalType: 'ServicePrincipal'
    }
  }
]

@description('Value for upload.account_url in config.yaml.')
output accountUrl string = storage.properties.primaryEndpoints.blob

@description('Value for upload.container in config.yaml.')
output container string = containerName
