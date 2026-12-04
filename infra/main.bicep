// Obsidian MCP server on Azure Container Apps (Consumption plan).
// One always-on replica (Obsidian Headless must stay connected to Obsidian Sync),
// public image from GHCR, OAuth state on a small Azure Files share.

@description('Azure region.')
param location string = resourceGroup().location

@description('Name of the Container App (also the first label of its URL).')
@minLength(2)
@maxLength(32)
param appName string = 'obsidian-mcp'

@description('Container image, e.g. ghcr.io/<owner>/obsidian-mcp:<sha>.')
param image string

@description('Remote vault name or id in Obsidian Sync.')
param obsidianVault string

@secure()
@description('Obsidian Headless auth token (from `ob login`).')
param obsidianAuthToken string

@secure()
@description('End-to-end encryption password; leave empty for standard encryption vaults.')
param obsidianVaultPassword string = ''

@description('GitHub OAuth App client id. Leave empty on the very first deploy (to learn the URL).')
param githubClientId string = ''

@secure()
param githubClientSecret string = ''

@description('Comma-separated GitHub logins allowed to use the server.')
param allowedGithubUsers string

@secure()
@description('Random secret that signs the tokens this server issues to Claude.')
param jwtSigningKey string

@secure()
@description('Fernet key that encrypts the OAuth state at rest.')
param storageEncryptionKey string

var suffix = uniqueString(resourceGroup().id, appName)
var oauthShare = 'oauth'

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${appName}-logs'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    workspaceCapping: { dailyQuotaGb: json('0.1') } // keeps log costs ~0
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('obsmcp${suffix}', 24)
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource share 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = {
  name: '${storage.name}/default/${oauthShare}'
  properties: { shareQuota: 1 }
}

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${appName}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

resource envStorage 'Microsoft.App/managedEnvironments/storages@2024-03-01' = {
  parent: env
  name: oauthShare
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: storage.listKeys().keys[0].value
      shareName: oauthShare
      accessMode: 'ReadWrite'
    }
  }
  dependsOn: [ share ]
}

var fqdn = '${appName}.${env.properties.defaultDomain}'

var baseSecrets = [
  { name: 'obsidian-auth-token', value: obsidianAuthToken }
  { name: 'jwt-signing-key', value: jwtSigningKey }
  { name: 'storage-encryption-key', value: storageEncryptionKey }
]
var passwordSecret = empty(obsidianVaultPassword) ? [] : [ { name: 'obsidian-vault-password', value: obsidianVaultPassword } ]
var oauthSecret = empty(githubClientSecret) ? [] : [ { name: 'github-client-secret', value: githubClientSecret } ]

var baseEnv = [
  { name: 'REQUIRE_AUTH', value: 'true' }
  { name: 'BASE_URL', value: 'https://${fqdn}' }
  { name: 'OBSIDIAN_SYNC_ENABLED', value: 'true' }
  { name: 'OBSIDIAN_VAULT', value: obsidianVault }
  { name: 'OBSIDIAN_DEVICE_NAME', value: 'obsidian-mcp (Azure)' }
  { name: 'OBSIDIAN_AUTH_TOKEN', secretRef: 'obsidian-auth-token' }
  { name: 'GITHUB_CLIENT_ID', value: githubClientId }
  { name: 'ALLOWED_GITHUB_USERS', value: allowedGithubUsers }
  { name: 'JWT_SIGNING_KEY', secretRef: 'jwt-signing-key' }
  { name: 'STORAGE_ENCRYPTION_KEY', secretRef: 'storage-encryption-key' }
  { name: 'OAUTH_STORAGE_DIR', value: '/mnt/oauth' }
]
var passwordEnv = empty(obsidianVaultPassword) ? [] : [ { name: 'OBSIDIAN_VAULT_PASSWORD', secretRef: 'obsidian-vault-password' } ]
var oauthEnv = empty(githubClientSecret) ? [] : [ { name: 'GITHUB_CLIENT_SECRET', secretRef: 'github-client-secret' } ]

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      secrets: concat(baseSecrets, passwordSecret, oauthSecret)
    }
    template: {
      terminationGracePeriodSeconds: 60 // lets pending Obsidian Sync uploads finish
      containers: [
        {
          name: 'app'
          image: image
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: concat(baseEnv, passwordEnv, oauthEnv)
          probes: [
            { type: 'Startup', httpGet: { path: '/livez', port: 8000 }, periodSeconds: 5, failureThreshold: 24 }
            { type: 'Liveness', httpGet: { path: '/livez', port: 8000 }, periodSeconds: 30 }
            // Ready only once the vault is fully downloaded from Obsidian Sync.
            { type: 'Readiness', httpGet: { path: '/health', port: 8000 }, periodSeconds: 10, failureThreshold: 3 }
          ]
          volumeMounts: [ { volumeName: 'oauth', mountPath: '/mnt/oauth' } ]
        }
      ]
      volumes: [
        {
          name: 'oauth'
          storageType: 'AzureFile'
          storageName: envStorage.name
          mountOptions: 'uid=1000,gid=1000,dir_mode=0700,file_mode=0600,nobrl'
        }
      ]
      // Exactly one replica: one Obsidian Sync client, one write lock, always connected.
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output url string = 'https://${fqdn}'
output mcpUrl string = 'https://${fqdn}/mcp'
output oauthCallbackUrl string = 'https://${fqdn}/auth/callback'
