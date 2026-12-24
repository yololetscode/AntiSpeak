# WebApp Security Guidance

Reference guide for all agents working on authentication, authorization, credentials, secrets, tenant onboarding, or security-sensitive web/API operations in AzureMaster. **Read the relevant section before modifying auth, connection, credential, token, or permission code.**

> This document is a living knowledge base. Whenever you learn a new verified best practice for authentication, web security, or a cloud vendor's identity model, add it to the appropriate section below with concise, actionable guidance.

---

## 1. Core Principles

1. **Least privilege at runtime.** Ongoing background syncs, audits, and normal user sessions must request and hold only the minimum permissions required for their task (read-only for Audit/Sync).
2. **Separate one-time onboarding (bootstrap) from ongoing runtime.** Elevated privileges (such as Global Admin or directory-write scopes) may be used **once** during client onboarding to establish consent, verify/configure visibility, and assign read-only roles. Never persist elevated or write scopes on the runtime application credential or refresh token.
3. **Never leak secrets or tokens.** Access/refresh tokens stay in server memory or encrypted/0600 server-side storage—never in browser storage (`localStorage`/`sessionStorage`), logs, error bodies, fixtures, or SQL rows. Always sanitize error text before storing or returning it.
4. **Never treat unreadable/denied as healthy or absent.** If a permission check or security probe returns `403`, timeout, or error, report it explicitly as **unverified/unreadable** with a sanitized reason—never silently assume it passed.
5. **Preserve existing configuration when remediating.** Any remediation command or API call that updates array/tag fields (e.g., Entra `tags`) must preserve existing values rather than overwriting them.
6. **Loopback & origin enforcement.** Keep the local API bound to `127.0.0.1`, enforce `Host` validation, reject cross-origin state-changing requests, require `X-Api-Version: 1`, and enforce local RBAC on every route.

---

## 2. Vendor Guidance

### 2.1 Microsoft Entra ID & Microsoft Graph

#### Enterprise Application visibility (`WindowsAzureActiveDirectoryIntegratedApp`)
- **Rule:** In the Microsoft Entra admin center, **Enterprise applications → All applications** defaults to the filter **`Application type == Enterprise Applications`**. Only service principals whose `tags` array contains `"WindowsAzureActiveDirectoryIntegratedApp"` appear under that filter.
- **Why it is sometimes missing:**
  - Service principals created manually via Azure CLI, PowerShell, or Microsoft Graph API without explicitly specifying `tags` omit it.
  - The service principal auto-created in the app registration's **own home tenant** often lacks `WindowsAzureActiveDirectoryIntegratedApp` until it is added.
- **How to verify (read-only, requires only `Application.Read.All`):**
  ```http
  GET https://graph.microsoft.com/v1.0/servicePrincipals?$filter=appId eq '{client-id}'&$select=id,appId,displayName,tags
  ```
  Confirm `"WindowsAzureActiveDirectoryIntegratedApp"` is present in `value[0].tags`.
- **How to remediate (one-time, preserves existing tags):**
  - **Azure CLI:**
    ```bash
    az ad sp show --id {client-id} --query "{id:id,displayName:displayName,tags:tags}"
    az ad sp update --id {client-id} --add tags WindowsAzureActiveDirectoryIntegratedApp
    ```
  - **Microsoft Graph PowerShell:**
    ```powershell
    $sp = Get-MgServicePrincipal -Filter "appId eq '{client-id}'"
    $tags = @($sp.Tags) + 'WindowsAzureActiveDirectoryIntegratedApp' | Select-Object -Unique
    Update-MgServicePrincipal -ServicePrincipalId $sp.Id -Tags $tags
    ```
  - **Terraform (`azuread_service_principal`):** Set `enterprise = true` (or include `"WindowsAzureActiveDirectoryIntegratedApp"` in `tags`).
  - **Graph Explorer / REST:** `PATCH /v1.0/servicePrincipals/{service-principal-object-id}` with `{"tags": [...existingTags, "WindowsAzureActiveDirectoryIntegratedApp"]}` (requires `Application.ReadWrite.All` or `Directory.ReadWrite.All`).

#### Multi-tenant Onboarding & Admin Consent
- **Do not add write scopes permanently.** Never add `Application.ReadWrite.All` or `Directory.ReadWrite.All` to `RequiredScopes` in `internal/auth/auth.go`. Doing so grants the Enterprise App permanent write access to every client tenant.
- **Use the standard v2.0 admin-consent endpoint with `redirect_uri` for onboarding:**
  ```text
  https://login.microsoftonline.com/{client-tenant-id}/v2.0/adminconsent?client_id={client-id}&redirect_uri={redirect-uri}&scope=https://graph.microsoft.com/.default
  ```
  Entra redirects back to `redirect_uri` with `?admin_consent=True&tenant={tenant-id}`, which `/oauth/callback` handles cleanly. (Omitting `redirect_uri` or calling the legacy `/adminconsent` URL without a callback can leave the browser stalled on `/reprocess` after clicking **Accept**.)
  Entra instantiates the local service principal in the client tenant with only the declared read-only permissions and typically applies `WindowsAzureActiveDirectoryIntegratedApp` automatically for external client tenants.
- **Zero-PowerShell one-time tag bootstrap (pure Go + Microsoft Graph):** Rather than asking MSP engineers to run PowerShell or Azure CLI, AzureMaster runs a separate, short-lived OAuth 2.0 PKCE flow requesting `https://graph.microsoft.com/Application.ReadWrite.All` **without `offline_access`**. The token stays strictly in memory for the single `GET` + `PATCH` (or `POST`) `/v1.0/servicePrincipals` call in `azure.EnsureEnterpriseAppTag`, never touches the runtime session or refresh token, and is cleared immediately after.

#### Runtime Auth Model (Delegated vs. Unattended SaaS)
- **Current state:** AzureMaster uses OAuth 2.0 authorization-code + PKCE delegated sign-in (`internal/auth/auth.go`) with read-only Graph/ARM scopes.
- **Target SaaS state for unattended scheduled syncs:** Use **Application permissions** authenticated with a certificate or managed identity (never long-lived client secrets when avoidable) and least-privilege Azure RBAC `Reader` on target subscriptions. Delegated Global Admin refresh tokens inherit the admin's full tenant privileges and break upon password reset, MFA changes, or offboarding.

#### App Properties Note
- `"Visible to users?"` (`accountEnabled` / `HideApp` tag / user assignment) controls My Apps launcher visibility and is **distinct** from `WindowsAzureActiveDirectoryIntegratedApp`, which controls admin visibility under **Enterprise applications → All applications**.

---

## 3. Maintenance Log

- **2026-12-20:** Initial document created. Added core principles and Microsoft Entra ID vendor guidance covering `WindowsAzureActiveDirectoryIntegratedApp`, two-phase onboarding vs. least-privilege runtime, admin consent URL format, and target unattended auth guidance.
- **2026-12-20:** Updated multi-tenant onboarding guidance to use `/v2.0/adminconsent` with `redirect_uri` + `scope=https://graph.microsoft.com/.default` (handling `?admin_consent=True&tenant=...` on `/oauth/callback`) and documented the pure-Go, zero-PowerShell one-time bootstrap flow (`Application.ReadWrite.All` without `offline_access`, memory-only).

---

## 4. AntiSpeak LAN Security Addendum (2026-12-23)

- **Two-plane separation:**
  - LAN server (`0.0.0.0:8765`, HTTPS/WSS) accepts only RFC1918 private LAN and loopback clients (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`, `::1`).
  - Loopback control & pairing dashboard (`127.0.0.1:8766`, HTTP) binds strictly to `127.0.0.1` and never exposes LAN access.
- **TLS & Certificate Pinning:** Auto-generated self-signed X.509 certificate (`var/tls/cert.pem`, `var/tls/key.pem` mode `0600`) with SANs for active LAN IP(s), hostname, and loopback. Android pins the exact SHA-256 leaf certificate fingerprint.
- **Pairing & Authentication:**
  - 6-digit pairing code with 5-minute TTL, rate-limited at `5 attempts/min/IP`.
  - Pairing issues a 256-bit random bearer token stored SHA-256 hashed in `var/devices.json` (`0600`) and verified with constant-time comparison (`hmac.compare_digest`).
  - Internal hook/MCP endpoints (`/internal/reply`, `/internal/attach`, `/internal/speak`) require `X-AntiSpeak-Hook-Token` matching `var/hook.token` (`0600`).
- **Android Storage:** Bearer tokens and pinned TLS fingerprints are encrypted with Android Keystore `AES/GCM/NoPadding` before saving to `SharedPreferences` (no deprecated `security-crypto`).
- **No Secrets in Logs:** Pairing codes, bearer tokens, hook tokens, and private keys are never logged or returned in error bodies.
