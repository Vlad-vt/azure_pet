// Azure OpenAI for the embedding benchmark and the LLM-as-a-judge (offline evaluation only —
// the production request path stays on the CPU ONNX model; see docs/adr/004-embedding-provider.md).
//
// * Keyless: `disableLocalAuth: true`; callers use Entra ID tokens and need the
//   "Cognitive Services OpenAI User" role (assigned below to `userPrincipalId`).
// * Pay-per-token, no idle cost. Synthetic benchmark data only (no personal data).
// * `DataZoneStandard` keeps processing inside the EU data zone (GDPR); deployed to
//   germanywestcentral, the subscription's only allowed region with EU data-zone quota.
targetScope = 'resourceGroup'

param location string = 'germanywestcentral'

@description('Deployment type: DataZoneStandard = EU data zone processing.')
param deploymentSku string = 'DataZoneStandard'
param namePrefix string = 'skumatch'

@description('Object ID of the principal allowed to call the models (e.g. the signed-in user).')
param userPrincipalId string

@allowed(['User', 'ServicePrincipal'])
param userPrincipalType string = 'User'

@description('Embedding model capacity in thousands of tokens per minute.')
param embeddingCapacity int = 50

@description('Judge model capacity in thousands of tokens per minute.')
param judgeCapacity int = 50

param tags object = {
  project: 'skumatch'
  purpose: 'offline-evaluation'
  'managed-by': 'bicep'
}

var accountName = '${namePrefix}-aoai-${uniqueString(resourceGroup().id, location)}'

resource aoai 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: accountName
  location: location
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: accountName
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource embedding 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: aoai
  name: 'text-embedding-3-small'
  sku: {
    name: deploymentSku
    capacity: embeddingCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'text-embedding-3-small'
      version: '1'
    }
  }
}

resource judge 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: aoai
  name: 'gpt-4.1-mini'
  sku: {
    name: deploymentSku
    capacity: judgeCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-4.1-mini'
      version: '2025-04-14'
    }
  }
  dependsOn: [embedding] // deployments on one account must be created sequentially
}

// Cognitive Services OpenAI User
var openAiUserRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
)

resource userAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: aoai
  name: guid(aoai.id, userPrincipalId, openAiUserRole)
  properties: {
    principalId: userPrincipalId
    principalType: userPrincipalType
    roleDefinitionId: openAiUserRole
  }
}

output endpoint string = aoai.properties.endpoint
output accountName string = aoai.name
output embeddingDeployment string = embedding.name
output judgeDeployment string = judge.name
