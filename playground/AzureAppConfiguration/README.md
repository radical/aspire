# AzureAppConfiguration

An Aspire AppHost that shows how to use [Azure App Configuration](https://learn.microsoft.com/azure/azure-app-configuration/) with a .NET service, using the local emulator for development.

| Resource    | API                                                               | Behavior                                                                     |
|-------------|-------------------------------------------------------------------|------------------------------------------------------------------------------|
| `appconfig` | `AddAzureAppConfiguration("appconfig").RunAsEmulator(...)`        | Runs the App Configuration emulator container with its data bind-mounted.    |
| `web`       | `AddDotnetProject("web", ...).WithReference(appConfig)`           | Runs `AzureAppConfiguration.Web`, which loads configuration from `appconfig`. |

The `web` project registers the App Configuration provider with a 10-second refresh interval and exposes `GET /message`, which returns the `Message` key from the store. Add or change a `Message` key-value in the emulator and the endpoint reflects the new value after the next refresh.

## Prerequisites

- [Aspire CLI](https://learn.microsoft.com/dotnet/aspire/) on PATH
- .NET SDK
- A container runtime such as Docker or Podman (for the emulator)

## Run

```bash
aspire run
```

Open the dashboard, find the `appconfig` and `web` resources, then browse to the `web` endpoint at `/message`.
