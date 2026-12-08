// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Net.Sockets;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using Aspire.Dashboard.Model;
using Aspire.Hosting.ApplicationModel;
using Aspire.Hosting.Tests.Utils;
using Aspire.Hosting.Utils;
using Aspire.TestUtilities;
using k8s.Autorest;
using Microsoft.Data.SqlClient;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Diagnostics.HealthChecks;

namespace Aspire.Hosting.Azure.Tests;

public class AzureSqlExtensionsTests(ITestOutputHelper testOutputHelper)
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task RunAsEmulatorUsesAzureSqlImageAndLocalDatabase(bool addDatabaseBefore)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var sql = builder.AddAzureSqlServer("sql");
        var password = builder.AddParameter("password", "test-password", secret: true);
        var database = addDatabaseBefore ? sql.AddDatabase("db", "appdb") : null;

        var result = sql.RunAsEmulator(container =>
        {
            Assert.Equal("mssql/azure-sql-db-server", container.Resource.Annotations.OfType<ContainerImageAnnotation>().Single().Image);
            container.WithPassword(password)
                .WithDataVolume("azure-sql-data")
                .WithEndpoint("tcp", endpoint => endpoint.AllocatedEndpoint = new AllocatedEndpoint(endpoint, "localhost", 12455));
        });

        database ??= sql.AddDatabase("db", "appdb");

        Assert.Same(sql, result);
        var server = Assert.IsType<SqlServerServerResource>(builder.Resources.Single(resource => resource.Name == "sql"));
        var innerDatabase = Assert.IsType<SqlServerDatabaseResource>(builder.Resources.Single(resource => resource.Name == "db"));
        Assert.Same(server, innerDatabase.Parent);
        Assert.Same(server, sql.Resource.InnerResource);
        Assert.Same(innerDatabase, database.Resource.InnerResource);
        Assert.Single(server.Annotations.OfType<EmulatorResourceAnnotation>());
        var image = Assert.Single(server.Annotations.OfType<ContainerImageAnnotation>());
        Assert.Equal("mcr.microsoft.com", image.Registry);
        Assert.Equal("mssql/azure-sql-db-server", image.Image);
        Assert.Equal("latest", image.Tag);
        Assert.Equal(1433, Assert.Single(server.Annotations.OfType<EndpointAnnotation>()).TargetPort);
        var mount = Assert.Single(server.Annotations.OfType<ContainerMountAnnotation>());
        Assert.Equal("/var/opt/mssql", mount.Target);
        Assert.Equal("azure-sql-data", mount.Source);
        Assert.Single(server.Annotations.OfType<HealthCheckAnnotation>());

        var environment = await EnvironmentVariableEvaluator.GetEnvironmentVariablesAsync(server, DistributedApplicationOperation.Run, TestServiceProvider.Instance);
        Assert.Equal("Y", environment["ACCEPT_EULA"]);
        Assert.Equal("test-password", environment["MSSQL_SA_PASSWORD"]);
        Assert.Equal("Server=127.0.0.1,12455;User ID=sa;Password=test-password;TrustServerCertificate=true;Database=appdb",
            await database.Resource.ConnectionStringExpression.GetValueAsync(default));
    }

    [Fact]
    public void RunAsEmulatorDoesNotChangePublishModel()
    {
        using var builder = TestDistributedApplicationBuilder.Create(DistributedApplicationOperation.Publish, testOutputHelper);
        var sql = builder.AddAzureSqlServer("sql");
        var database = sql.AddDatabase("db");
        var originalResources = builder.Resources.ToArray();

        var result = sql.RunAsEmulator(_ => Assert.Fail("The container callback must not run when publishing."));

        Assert.Same(sql, result);
        Assert.Equal(originalResources, builder.Resources.ToArray());
        Assert.False(sql.Resource.IsContainer);
        Assert.Null(database.Resource.InnerResource);
        Assert.Equal("Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\"Active Directory Default\"",
            sql.Resource.ConnectionStringExpression.ValueExpression);
    }

    [Fact]
    public void RunAsEmulatorAllowsImageCustomization()
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var sql = builder.AddAzureSqlServer("sql").RunAsEmulator(container => container.WithImage("custom-azure-sql", "test"));

        var image = Assert.Single(sql.Resource.Annotations.OfType<ContainerImageAnnotation>());
        Assert.Equal("custom-azure-sql", image.Image);
        Assert.Equal("test", image.Tag);
    }

    [Fact]
    public void RunAsEmulatorRejectsNullBuilder()
    {
        IResourceBuilder<AzureSqlServerResource> builder = null!;

        Assert.Throws<ArgumentNullException>(() => builder.RunAsEmulator());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    [RequiresFeature(TestFeature.ContainerRuntime)]
    public async Task RunAsEmulatorCreatesDatabasesOnAzureSqlEngine(bool addDatabaseBefore)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var sql = builder.AddAzureSqlServer("sql");
        var database = addDatabaseBefore ? sql.AddDatabase("db", "app-db]quoted") : null;
        sql.RunAsEmulator();
        database ??= sql.AddDatabase("db", "app-db]quoted");
        var secondDatabase = sql.AddDatabase("second-db");

        await using var app = builder.Build();
        using var startupTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
        await app.StartAsync(startupTimeout.Token);

        using var queryTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(2));
        foreach (var db in new[] { database, secondDatabase })
        {
            await app.ResourceNotifications.WaitForResourceHealthyAsync(db.Resource.Name, queryTimeout.Token);
            await using var connection = new SqlConnection(await db.Resource.ConnectionStringExpression.GetValueAsync(queryTimeout.Token));
            await connection.OpenAsync(queryTimeout.Token);
            await using var command = connection.CreateCommand();
            command.CommandText = "SELECT DB_NAME(), CAST(SERVERPROPERTY('EngineEdition') AS int)";
            await using var reader = await command.ExecuteReaderAsync(queryTimeout.Token);
            Assert.True(await reader.ReadAsync(queryTimeout.Token));
            Assert.Equal(db.Resource.DatabaseName, reader.GetString(0));
            Assert.Equal(5, reader.GetInt32(1));
        }
    }

    [Theory]
    [InlineData("kill")]
    [InlineData("oom")]
    [InlineData("restart")]
    public void SqlEmulatorReplacementRejectsDockerInterventionBeforeExit(string action)
    {
        var id = new string('a', 64);
        var events = string.Join('\n',
            DockerEvent(id, "start", 2),
            DockerEvent(id, action, 3),
            DockerEvent(id, "die", 4));

        Assert.False(HasSqlContainerLifecycleEvidence(id, DateTimeOffset.UnixEpoch.AddSeconds(1), events, requireDestroyed: false));
    }

    [Theory]
    [InlineData("missing-start")]
    [InlineData("missing-die")]
    [InlineData("wrong-id")]
    [InlineData("wrong-exit")]
    [InlineData("outside-scope")]
    [InlineData("reordered")]
    [InlineData("wrong-destroy")]
    public void SqlEmulatorReplacementRejectsIncompleteDockerLifecycle(string scenario)
    {
        var id = new string('a', 64);
        var otherId = new string('b', 64);
        var start = DockerEvent(id, "start", 2);
        var die = DockerEvent(id, "die", 4);
        var events = scenario switch
        {
            "missing-start" => die,
            "missing-die" => start,
            "wrong-id" => string.Join('\n', DockerEvent(otherId, "start", 2), die),
            "wrong-exit" => string.Join('\n', start, DockerEvent(id, "die", 4, "137")),
            "outside-scope" => string.Join('\n', DockerEvent(id, "start", 0), die),
            "reordered" => string.Join('\n', die, start),
            "wrong-destroy" => string.Join('\n', start, die, DockerEvent(otherId, "destroy", 5)),
            _ => throw new ArgumentOutOfRangeException(nameof(scenario))
        };
        if (scenario != "wrong-destroy")
        {
            events += "\n" + DockerEvent(id, "destroy", 5);
        }

        Assert.False(HasSqlContainerLifecycleEvidence(id, DateTimeOffset.UnixEpoch.AddSeconds(1), events, requireDestroyed: true));
    }

    [Theory]
    [InlineData(null, "complete", true)]
    [InlineData("", "complete", true)]
    [InlineData("docker", "complete", true)]
    [InlineData("podman", "complete", false)]
    [InlineData(null, "other-engine", false)]
    [InlineData(null, "other-container", false)]
    [InlineData(null, "missing-destroy", false)]
    [InlineData(null, "short-id", false)]
    public async Task SqlEmulatorReplacementRequiresMatchingDockerLifecycle(string? runtime, string scenario, bool expected)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var configuration = new ConfigurationManager();
        if (runtime is not null)
        {
            configuration["DcpPublisher:ContainerRuntime"] = runtime;
        }
        var id = new string('a', 64);
        var snapshot = new CustomResourceSnapshot
        {
            ResourceType = "Container",
            State = KnownResourceStates.Exited,
            ExitCode = 1,
            Properties = [new(KnownProperties.Container.Id, scenario == "short-id" ? "short-id" : id)]
        };
        var cleanedUp = false;

        Assert.Equal(expected, await ConfirmSqlEmulatorCleanupAsync(
            new ResourceEvent(server, "sql-replacement", snapshot), DateTimeOffset.UnixEpoch.AddSeconds(1), configuration,
            ReadDockerEvidenceAsync, token =>
            {
                token.ThrowIfCancellationRequested();
                cleanedUp = true;
                return Task.CompletedTask;
            }));
        Assert.Equal(expected || scenario == "missing-destroy", cleanedUp);

        Task<string> ReadDockerEvidenceAsync(string[] arguments, CancellationToken token)
        {
            token.ThrowIfCancellationRequested();
            if (arguments[0] == "version")
            {
                return Task.FromResult(JsonSerializer.Serialize(new[] { new { Name = scenario == "other-engine" ? "Podman Engine" : "Engine" } }));
            }

            var eventId = scenario == "other-container" ? new string('b', 64) : id;
            var events = string.Join('\n', DockerEvent(eventId, "start", 2), DockerEvent(eventId, "die", 4));
            if (cleanedUp && scenario != "missing-destroy")
            {
                events += "\n" + DockerEvent(eventId, "destroy", 5);
            }

            return Task.FromResult(events);
        }
    }

    private static string DockerEvent(string id, string action, int seconds, string exitCode = "1")
        => JsonSerializer.Serialize(new
        {
            Type = "container",
            Action = action,
            Actor = new { ID = id, Attributes = new { exitCode } },
            timeNano = seconds * 1_000_000_000L
        });

    private static bool HasSqlContainerLifecycleEvidence(string containerId, DateTimeOffset since, string events, bool requireDestroyed)
    {
        var started = false;
        var died = false;
        var destroyed = false;
        var previousTimestamp = (since.UtcTicks - DateTimeOffset.UnixEpoch.UtcTicks) * 100;
        using var reader = new StringReader(events);
        while (reader.ReadLine() is { } line)
        {
            // Docker's --format "{{json .}}" emits one event per line:
            // {"Type":"container","Action":"die","Actor":{"ID":"<full ID>",
            //  "Attributes":{"exitCode":"1"}},"timeNano":1796701844066972859}
            using var document = JsonDocument.Parse(line);
            var item = document.RootElement;
            if (item.ValueKind != JsonValueKind.Object ||
                !item.TryGetProperty("Type", out var type) || type.ValueKind != JsonValueKind.String || type.GetString() != "container" ||
                !item.TryGetProperty("Action", out var action) || action.ValueKind != JsonValueKind.String ||
                !item.TryGetProperty("Actor", out var actor) || actor.ValueKind != JsonValueKind.Object ||
                !actor.TryGetProperty("ID", out var id) || id.ValueKind != JsonValueKind.String || id.GetString() != containerId ||
                !item.TryGetProperty("timeNano", out var time) || time.ValueKind != JsonValueKind.Number ||
                !time.TryGetInt64(out var timestamp) || timestamp < previousTimestamp)
            {
                return false;
            }

            previousTimestamp = timestamp;
            switch (action.GetString())
            {
                case "kill" or "oom" or "restart":
                    return false;
                case "start":
                    if (started || died)
                    {
                        return false;
                    }
                    started = true;
                    break;
                case "die":
                    if (!started || died ||
                        !actor.TryGetProperty("Attributes", out var attributes) || attributes.ValueKind != JsonValueKind.Object ||
                        !attributes.TryGetProperty("exitCode", out var exitCode) || exitCode.ValueKind != JsonValueKind.String || exitCode.GetString() != "1")
                    {
                        return false;
                    }
                    died = true;
                    break;
                case "destroy":
                    if (!died || destroyed)
                    {
                        return false;
                    }
                    destroyed = true;
                    break;
            }
        }

        // Docker replays at most its last 256 events. Seeing start in the retained
        // ordered suffix establishes coverage through die (and destroy after cleanup).
        // https://docs.docker.com/reference/cli/docker/system/events/
        return started && died && (!requireDestroyed || destroyed);
    }

    [Fact]
    public async Task SqlEmulatorReplacementRecognizesRecordedLsaStartupFailure()
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var app = builder.Build();
        await app.ResourceNotifications.PublishUpdateAsync(server, snapshot => snapshot with { State = KnownResourceStates.Starting });
        await app.ResourceNotifications.PublishUpdateAsync(server, "sql-replacement", snapshot => snapshot with
        {
            State = KnownResourceStates.Exited,
            ExitCode = 1
        });
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        Assert.NotNull(await GetSqlEmulatorLsaStartupFailureAsync(app.ResourceNotifications, server.Name,
            id => ReadRecordedSqlLogsAsync(id, "sql-replacement",
            [
                "2026-12-08T03:50:44.066956555Z ** ERROR: Failed to flush deferred LSA registry changes; status=0xc0000001",
                "2026-12-08T03:50:44.066972859Z ** ERROR: Failed to launch LSA; status=0xc0000001"
            ]), timeout.Token));
    }

    [Theory]
    [InlineData("not ", "")]
    [InlineData("", " trailing text")]
    public async Task SqlEmulatorReplacementRejectsInexactLsaMessages(string prefix, string suffix)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var app = builder.Build();
        await app.ResourceNotifications.PublishUpdateAsync(server, "sql-replacement", snapshot => snapshot with
        {
            State = KnownResourceStates.Exited,
            ExitCode = 1
        });
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));

        Assert.Null(await GetSqlEmulatorLsaStartupFailureAsync(app.ResourceNotifications, server.Name,
            id => ReadRecordedSqlLogsAsync(id, "sql-replacement",
            [
                $"{prefix}** ERROR: Failed to flush deferred LSA registry changes; status=0xc0000001{suffix}",
                $"{prefix}** ERROR: Failed to launch LSA; status=0xc0000001{suffix}"
            ]), timeout.Token));
    }

    [Theory]
    [InlineData(null, "0xc0000001", 1, "Exited", false)]
    [InlineData("0xc0000001", null, 1, "Exited", false)]
    [InlineData("0xc0000002", "0xc0000001", 1, "Exited", false)]
    [InlineData("0xc0000001", "0xc0000002", 1, "Exited", false)]
    [InlineData("0xc0000001", "0xc0000001", 0, "Exited", false)]
    [InlineData("0xc0000001", "0xc0000001", 137, "Exited", false)]
    [InlineData("0xc0000001", "0xc0000001", 1, "Running", false)]
    [InlineData("0xc0000001", "0xc0000001", 1, "Exited", true)]
    public async Task SqlEmulatorReplacementRejectsOtherFailures(string? flushStatus, string? launchStatus, int exitCode, string state, bool ready)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var app = builder.Build();
        await app.ResourceNotifications.PublishUpdateAsync(server, "sql-replacement", snapshot => snapshot with
        {
            State = state,
            ExitCode = exitCode
        });
        var messages = new List<string>();
        if (flushStatus is not null)
        {
            messages.Add($"** ERROR: Failed to flush deferred LSA registry changes; status={flushStatus}");
        }

        if (launchStatus is not null)
        {
            messages.Add($"** ERROR: Failed to launch LSA; status={launchStatus}");
        }

        if (ready)
        {
            messages.Add("SQL Server is now ready for client connections.");
        }

        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));

        Assert.Null(await GetSqlEmulatorLsaStartupFailureAsync(app.ResourceNotifications, server.Name,
            id => ReadRecordedSqlLogsAsync(id, "sql-replacement", messages.ToArray()), timeout.Token));
    }

    [Theory]
    [InlineData("sql")]
    [InlineData("sql-first")]
    public async Task SqlEmulatorReplacementIgnoresOtherInstanceLogs(string logResourceId)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var app = builder.Build();
        await app.ResourceNotifications.PublishUpdateAsync(server, "sql-replacement", snapshot => snapshot with
        {
            State = KnownResourceStates.Exited,
            ExitCode = 1
        });
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));

        Assert.Null(await GetSqlEmulatorLsaStartupFailureAsync(app.ResourceNotifications, server.Name,
            id => ReadRecordedSqlLogsAsync(id, logResourceId,
            [
                "** ERROR: Failed to flush deferred LSA registry changes; status=0xc0000001",
                "** ERROR: Failed to launch LSA; status=0xc0000001"
            ]), timeout.Token));
    }

    [Theory]
    [InlineData("cancelled")]
    [InlineData("io")]
    [InlineData("kubernetes-not-found")]
    public async Task SqlEmulatorReplacementRejectsIncompleteDiagnosticRead(string failure)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var server = builder.AddContainer("sql", "unused").Resource;
        using var app = builder.Build();
        await app.ResourceNotifications.PublishUpdateAsync(server, "sql-replacement", snapshot => snapshot with
        {
            State = KnownResourceStates.Exited,
            ExitCode = 1
        });
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));

        Assert.Null(await GetSqlEmulatorLsaStartupFailureAsync(app.ResourceNotifications, server.Name, ReadIncompleteLogsAsync, timeout.Token));

        async IAsyncEnumerable<IReadOnlyList<LogLine>> ReadIncompleteLogsAsync(string resourceId)
        {
            await foreach (var batch in ReadRecordedSqlLogsAsync(resourceId, "sql-replacement",
            [
                "** ERROR: Failed to flush deferred LSA registry changes; status=0xc0000001",
                "** ERROR: Failed to launch LSA; status=0xc0000001"
            ]))
            {
                yield return batch;
            }

            if (failure == "cancelled")
            {
                // ResourceLogSource can end normally when cancellation interrupts a DCP read.
                timeout.Cancel();
            }
            else if (failure == "kubernetes-not-found")
            {
                using var response = new HttpResponseMessage(HttpStatusCode.NotFound);
                throw new HttpOperationException("Recorded Kubernetes log subresource 404.")
                {
                    Response = new HttpResponseMessageWrapper(response, string.Empty)
                };
            }
            else
            {
                throw new IOException("Recorded transport failure after a partial read.");
            }
        }
    }

    private static async IAsyncEnumerable<IReadOnlyList<LogLine>> ReadRecordedSqlLogsAsync(string resourceId, string logResourceId, string[] messages)
    {
        await Task.CompletedTask;
        if (resourceId == logResourceId)
        {
            yield return messages.Select((message, index) => new LogLine(index + 1, message, IsErrorMessage: true)).ToArray();
        }
    }

    private async Task<ResourceEvent?> GetSqlEmulatorLsaStartupFailureAsync(
        ResourceNotificationService notifications,
        string serverName,
        Func<string, IAsyncEnumerable<IReadOnlyList<LogLine>>> getLogs,
        CancellationToken cancellationToken)
    {
        try
        {
            // Replay the runtime snapshot, not the model-name placeholder. The parent
            // exit is published before the dependent database exits; bound any race.
            var server = await notifications.WaitForResourceAsync(serverName,
                e => e.ResourceId != serverName &&
                    (e.Snapshot.State?.Text == KnownResourceStates.Exited && e.Snapshot.ExitCode is not null ||
                     e.Snapshot.HealthStatus == HealthStatus.Healthy),
                cancellationToken);
            if (server.Snapshot.State?.Text != KnownResourceStates.Exited || server.Snapshot.ExitCode != 1)
            {
                return null;
            }

            var flushFailed = false;
            var launchFailed = false;
            var ready = false;
            var lineCount = 0;
            // GetAllAsync fetches finite retained logs with follow:false. Read to completion
            // before deciding, so a later ready line or failed/incomplete read cannot qualify.
            await foreach (var batch in getLogs(server.ResourceId).WithCancellation(cancellationToken))
            {
                foreach (var line in batch)
                {
                    if (++lineCount > 10_000)
                    {
                        testOutputHelper.WriteLine("Not retrying SQL emulator replacement: startup diagnostics exceeded 10000 log lines.");
                        return null;
                    }

                    // DCP content is "<ISO timestamp> ** ERROR: ...status=0xc0000001".
                    // Strip only a timestamp; unrelated prefixes and suffixes must not match.
                    var message = line.Content;
                    var separator = message.IndexOf(' ');
                    if (separator > 0 && DateTimeOffset.TryParse(message.AsSpan(0, separator), CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind, out _))
                    {
                        message = message[(separator + 1)..];
                    }

                    flushFailed |= message == "** ERROR: Failed to flush deferred LSA registry changes; status=0xc0000001";
                    launchFailed |= message == "** ERROR: Failed to launch LSA; status=0xc0000001";
                    ready |= line.Content.Contains("SQL Server is now ready for client connections", StringComparison.Ordinal);
                }
            }

            cancellationToken.ThrowIfCancellationRequested();
            return flushFailed && launchFailed && !ready ? server : null;
        }
        catch (Exception ex) when (ex is OperationCanceledException or IOException or HttpRequestException or HttpOperationException)
        {
            // Diagnostics are best effort: an inconclusive read must preserve the original
            // database-readiness exception, not replace it or authorize a retry.
            testOutputHelper.WriteLine($"Not retrying SQL emulator replacement: startup diagnostics failed ({ex.GetType().Name}).");
            return null;
        }
    }

    private async Task<bool> ConfirmSqlEmulatorCleanupAsync(
        ResourceEvent server, DateTimeOffset since, IConfiguration configuration,
        Func<string[], CancellationToken, Task<string>> readDockerEvidence,
        Func<CancellationToken, Task> cleanup)
    {
        var runtime = configuration["DcpPublisher:ContainerRuntime"];
        if (string.IsNullOrEmpty(runtime))
        {
            runtime = configuration["ASPIRE_CONTAINER_RUNTIME"] ?? configuration["DOTNET_ASPIRE_CONTAINER_RUNTIME"];
        }

        var containerId = server.Snapshot.Properties.FirstOrDefault(p => p.Name == KnownProperties.Container.Id)?.Value as string;
        if ((!string.IsNullOrEmpty(runtime) && runtime != "docker") || containerId is not { Length: 64 } ||
            !containerId.All(c => c is >= '0' and <= '9' or >= 'a' and <= 'f'))
        {
            testOutputHelper.WriteLine("Not retrying SQL emulator replacement: non-Docker override or missing full container ID.");
            return false;
        }

        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(1));
            // With auto-detection, require a real Docker Engine and its complete lifecycle
            // for the exact DCP container ID; a Docker CLI on PATH alone proves nothing.
            using var version = JsonDocument.Parse(await readDockerEvidence(
                ["version", "--format", "{{json .Server.Components}}"], timeout.Token));
            if (version.RootElement.ValueKind != JsonValueKind.Array ||
                !version.RootElement.EnumerateArray().Any(component =>
                    component.ValueKind == JsonValueKind.Object &&
                    component.TryGetProperty("Name", out var name) && name.ValueKind == JsonValueKind.String && name.GetString() == "Engine"))
            {
                testOutputHelper.WriteLine("Not retrying SQL emulator replacement: Docker Engine identity was not confirmed.");
                return false;
            }

            if (!await HasLifecycleAsync(requireDestroyed: false))
            {
                testOutputHelper.WriteLine("Not retrying SQL emulator replacement: uninterrupted Docker start and exit 1 were not proven.");
                return false;
            }

            // StopAsync can discard DCP cleanup failure/timeout. Require independent positive
            // destruction evidence before allowing another AppHost to mount this volume.
            await cleanup(timeout.Token);
            if (!await HasLifecycleAsync(requireDestroyed: true))
            {
                testOutputHelper.WriteLine("Not retrying SQL emulator replacement: destruction of the failed container was not proven.");
                return false;
            }

            timeout.Token.ThrowIfCancellationRequested();
            return true;

            async Task<bool> HasLifecycleAsync(bool requireDestroyed)
            {
                var events = await readDockerEvidence(
                [
                    "events", "--since", since.ToString("O", CultureInfo.InvariantCulture),
                    "--until", DateTimeOffset.UtcNow.ToString("O", CultureInfo.InvariantCulture),
                    "--filter", "type=container", "--filter", $"container={containerId}",
                    "--format", "{{json .}}"
                ], timeout.Token);
                return HasSqlContainerLifecycleEvidence(containerId, since, events, requireDestroyed);
            }
        }
        catch (Exception ex) when (ex is OperationCanceledException or TimeoutException or IOException or Win32Exception or JsonException)
        {
            testOutputHelper.WriteLine($"Not retrying SQL emulator replacement: Docker lifecycle/cleanup evidence unavailable ({ex.GetType().Name}).");
            return false;
        }
    }

    private static async Task<string> RunSqlDockerProbeAsync(string[] arguments, CancellationToken cancellationToken)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(TimeSpan.FromSeconds(10));
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo("docker")
            {
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true
            }
        };
        foreach (var argument in arguments)
        {
            process.StartInfo.ArgumentList.Add(argument);
        }

        if (!process.Start())
        {
            throw new IOException("Docker evidence probe could not start.");
        }

        try
        {
            var stdout = ReadBoundedAsync(process.StandardOutput, 65_536);
            var stderr = ReadBoundedAsync(process.StandardError, 4096);
            await Task.WhenAll(stdout, stderr, process.WaitForExitAsync(timeout.Token)).WaitAsync(timeout.Token);
            timeout.Token.ThrowIfCancellationRequested();
            if (process.ExitCode != 0)
            {
                throw new IOException("Docker evidence probe exited unsuccessfully.");
            }

            return await stdout;
        }
        finally
        {
            if (!process.HasExited)
            {
                try
                {
                    process.Kill(entireProcessTree: true);
                }
                catch (InvalidOperationException) when (process.HasExited)
                {
                    // The bounded probe exited between the state check and Kill.
                }
                await process.WaitForExitAsync(CancellationToken.None).WaitAsync(TimeSpan.FromSeconds(5), CancellationToken.None);
            }
        }

        async Task<string> ReadBoundedAsync(StreamReader reader, int limit)
        {
            var output = new StringBuilder();
            var buffer = new char[4096];
            while (await reader.ReadAsync(buffer, timeout.Token) is var length && length > 0)
            {
                if (output.Length + length > limit)
                {
                    throw new IOException("Docker evidence probe output exceeded its limit.");
                }

                output.Append(buffer, 0, length);
            }

            return output.ToString();
        }
    }

    [Fact]
    [RequiresFeature(TestFeature.ContainerRuntime)]
    public async Task RunAsEmulatorWithDataVolumePersistsStateBetweenContainerRecreations()
    {
        const string databaseName = "persisted-db";
        const string password = "Test-Passw0rd!";
        const string persistedValue = "survives-recreation";
        const string imageDigest = "c36cb405ed3bffa9f0a046213ee35a7f50915f7d651342ccc26f6f1b2a710671";
        const string captureLabel = "aspire-sql-restart-diagnosis=true";

        string? volumeName = null;

        try
        {
            using var builder1 = TestDistributedApplicationBuilder.Create(testOutputHelper);
            var sql1 = builder1.AddAzureSqlServer("sql");
            var generatedVolumeName = VolumeNameGenerator.Generate(sql1, nameof(RunAsEmulatorWithDataVolumePersistsStateBetweenContainerRecreations));
            volumeName = generatedVolumeName;
            DockerUtils.AttemptDeleteDockerVolume(generatedVolumeName, throwOnFailure: true);

            var password1 = builder1.AddParameter("password", password, secret: true);
            sql1.RunAsEmulator(container => container.WithPassword(password1).WithDataVolume(generatedVolumeName)
                .WithImageSHA256(imageDigest).WithContainerRuntimeArgs("--label", captureLabel));
            var database1 = sql1.AddDatabase("db", databaseName);

            using (var app1 = builder1.Build())
            {
                using var startupTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
                await app1.StartAsync(startupTimeout.Token);

                using var databaseTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
                await app1.ResourceNotifications.WaitForResourceHealthyAsync(database1.Resource.Name, databaseTimeout.Token);

                await using var connection = new SqlConnection(await database1.Resource.ConnectionStringExpression.GetValueAsync(databaseTimeout.Token));
                await connection.OpenAsync(databaseTimeout.Token);
                await using var command = connection.CreateCommand();
                command.CommandText = """
                    CREATE TABLE [PersistenceCheck] ([Value] nvarchar(100) NOT NULL);
                    INSERT INTO [PersistenceCheck] ([Value]) VALUES (@value);
                    """;
                command.Parameters.AddWithValue("@value", persistedValue);
                await command.ExecuteNonQueryAsync(databaseTimeout.Token);
                testOutputHelper.WriteLine($"First container inserted sentinel: {persistedValue}");

                await app1.StopAsync();
            }

            var workaroundEnabled = Environment.GetEnvironmentVariable("ASPIRE_SQL_LSA_WORKAROUND") == "1";
            for (var replacementAttempt = 0; ; replacementAttempt++)
            {
                using var builder2 = TestDistributedApplicationBuilder.Create(testOutputHelper);
                var sql2 = builder2.AddAzureSqlServer("sql");
                var password2 = builder2.AddParameter("password", password, secret: true);
                sql2.RunAsEmulator(container => container.WithPassword(password2).WithDataVolume(generatedVolumeName)
                    .WithImageSHA256(imageDigest).WithContainerRuntimeArgs("--label", captureLabel));
                var database2 = sql2.AddDatabase("db", databaseName);

                await using var app2 = builder2.Build();
                var replacementScopeStart = DateTimeOffset.UtcNow;
                using var startupTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
                await app2.StartAsync(startupTimeout.Token);

                using var databaseTimeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
                try
                {
                    await app2.ResourceNotifications.WaitForResourceHealthyAsync(database2.Resource.Name, databaseTimeout.Token);
                }
                catch (DistributedApplicationException) when (workaroundEnabled && replacementAttempt == 0 && !databaseTimeout.IsCancellationRequested)
                {
                    using var diagnosticTimeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
                    var failedServer = await GetSqlEmulatorLsaStartupFailureAsync(app2.ResourceNotifications, sql2.Resource.Name,
                        id => app2.Services.GetRequiredService<ResourceLoggerService>().GetAllAsync(id), diagnosticTimeout.Token);
                    if (failedServer is null || databaseTimeout.IsCancellationRequested ||
                        !await ConfirmSqlEmulatorCleanupAsync(failedServer, replacementScopeStart, builder2.Configuration,
                            RunSqlDockerProbeAsync, app2.StopAsync) ||
                        databaseTimeout.IsCancellationRequested)
                    {
                        throw;
                    }

                    testOutputHelper.WriteLine("Retrying SQL emulator replacement once after LSA startup failure (exit 1).");
                    // Await disposal before the next AppHost attaches the unchanged named volume.
                    continue;
                }

                await using var connection = new SqlConnection(await database2.Resource.ConnectionStringExpression.GetValueAsync(databaseTimeout.Token));
                await connection.OpenAsync(databaseTimeout.Token);
                await using var command = connection.CreateCommand();
                command.CommandText = "SELECT [Value] FROM [PersistenceCheck]";
                var actualValue = await command.ExecuteScalarAsync(databaseTimeout.Token);
                testOutputHelper.WriteLine($"Replacement container read sentinel: {actualValue}");
                Assert.Equal(persistedValue, actualValue);

                await app2.StopAsync();
                break;
            }
        }
        finally
        {
            if (volumeName is not null)
            {
                DockerUtils.AttemptDeleteDockerVolume(volumeName);
            }
        }
    }

    [Theory]
    // [InlineData(true, true)] this scenario is covered in RoleAssignmentTests.SqlSupport. The output doesn't match the pattern here because the role assignment isn't generated
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task AddAzureSqlServer(bool publishMode, bool useAcaInfrastructure)
    {
        using var builder = TestDistributedApplicationBuilder.Create(publishMode ? DistributedApplicationOperation.Publish : DistributedApplicationOperation.Run, testOutputHelper);

        var sql = builder.AddAzureSqlServer("sql");

        // database name same as the aspire resource name, free tier 
        sql.AddDatabase("db1");

        // set the database name, free tier 
        sql.AddDatabase("db2", "db2Name");

        // do not set any sku, use whatever is the default for Azure at that time
        sql.AddDatabase("db3", "db3Name").WithDefaultAzureSku();

        if (useAcaInfrastructure)
        {
            builder.AddAzureContainerAppEnvironment("env");

            // on ACA infrastructure, if there are no references to the resource,
            // then there won't be any roles created. So add a reference here.
            builder.AddContainer("api", "myimage")
                .WithReference(sql);
        }

        using var app = builder.Build();
        await ExecuteBeforeStartHooksAsync(app, default);

        var manifest = await AzureManifestUtils.GetManifestWithBicep(sql.Resource, skipPreparer: true);

        var expectedManifest = $$"""
            {
              "type": "azure.bicep.v0",
              "connectionString": "Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\u0022Active Directory Default\u0022",
              "path": "sql.module.bicep"
            }
            """;
        Assert.Equal(expectedManifest, manifest.ManifestNode.ToString(), ignoreLineEndingDifferences: true);

        await Verify(manifest.BicepText, extension: "bicep");
            
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task AddAzureSqlServerRunAsContainerProducesCorrectConnectionString(bool addDbBeforeRunAsContainer)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);

        var sql = builder.AddAzureSqlServer("sql");

        IResourceBuilder<AzureSqlDatabaseResource> db1 = null!;
        IResourceBuilder<AzureSqlDatabaseResource> db2 = null!;
        IResourceBuilder<AzureSqlDatabaseResource> db3 = null!;

        if (addDbBeforeRunAsContainer)
        {
            db1 = sql.AddDatabase("db1");
            db2 = sql.AddDatabase("db2", "db2Name");
            db3 = sql.AddDatabase("db3", "db3Name").WithDefaultAzureSku();
        }
        sql.RunAsContainer(c =>
        {
            c.WithEndpoint("tcp", e => e.AllocatedEndpoint = new AllocatedEndpoint(e, "localhost", 12455));
        });

        if (!addDbBeforeRunAsContainer)
        {
            db1 = sql.AddDatabase("db1");
            db2 = sql.AddDatabase("db2", "db2Name");
            db3 = sql.AddDatabase("db3", "db3Name").WithDefaultAzureSku();
        }

        Assert.True(sql.Resource.IsContainer(), "The resource should now be a container resource.");
        var serverConnectionString = await sql.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=", serverConnectionString);
        Assert.EndsWith(";TrustServerCertificate=true", serverConnectionString);

        var db1ConnectionString = await db1.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=", db1ConnectionString);
        Assert.EndsWith(";TrustServerCertificate=true;Database=db1", db1ConnectionString);

        var db2ConnectionString = await db2.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=", db2ConnectionString);
        Assert.EndsWith(";TrustServerCertificate=true;Database=db2Name", db2ConnectionString);

        var db3ConnectionString = await db3.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=", db3ConnectionString);
        Assert.EndsWith(";TrustServerCertificate=true;Database=db3Name", db3ConnectionString);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task AddAzureSqlServerRunAsContainerProducesCorrectPasswordAndPort(bool addDbBeforeRunAsContainer)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);

        var sql = builder.AddAzureSqlServer("sql");
        var pass = builder.AddParameter("pass", "p@ssw0rd1");

        IResourceBuilder<AzureSqlDatabaseResource> db1 = null!;
        IResourceBuilder<AzureSqlDatabaseResource> db2 = null!;
        IResourceBuilder<AzureSqlDatabaseResource> db3 = null!;

        if (addDbBeforeRunAsContainer)
        {
            db1 = sql.AddDatabase("db1");
            db2 = sql.AddDatabase("db2", "db2Name");
            db3 = sql.AddDatabase("db3", "db3Name").WithDefaultAzureSku();
        }

        IResourceBuilder<SqlServerServerResource>? innerSql = null;
        sql.RunAsContainer(configureContainer: c =>
        {
            c.WithEndpoint("tcp", e => e.AllocatedEndpoint = new AllocatedEndpoint(e, "localhost", 12455))
                .WithHostPort(12455)
                .WithPassword(pass);
            innerSql = c;
        });

        Assert.NotNull(innerSql);

        if (!addDbBeforeRunAsContainer)
        {
            db1 = sql.AddDatabase("db1");
            db2 = sql.AddDatabase("db2", "db2Name");
            db3 = sql.AddDatabase("db3", "db3Name").WithDefaultAzureSku();
        }

        var endpoint = Assert.Single(innerSql.Resource.Annotations.OfType<EndpointAnnotation>());
        Assert.Equal(1433, endpoint.TargetPort);
        Assert.False(endpoint.IsExternal);
        Assert.Equal("tcp", endpoint.Name);
        Assert.Equal(12455, endpoint.Port);
        Assert.Equal(ProtocolType.Tcp, endpoint.Protocol);
        Assert.Equal("tcp", endpoint.Transport);
        Assert.Equal("tcp", endpoint.UriScheme);

        Assert.True(sql.Resource.IsContainer(), "The resource should now be a container resource.");
        var serverConnectionString = await sql.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.Equal("Server=127.0.0.1,12455;User ID=sa;Password=p@ssw0rd1;TrustServerCertificate=true", serverConnectionString);

        var db1ConnectionString = await db1.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=p@ssw0rd1;TrustServerCertificate=true;Database=db1", db1ConnectionString);

        var db2ConnectionString = await db2.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=p@ssw0rd1;TrustServerCertificate=true;Database=db2Name", db2ConnectionString);

        var db3ConnectionString = await db3.Resource.ConnectionStringExpression.GetValueAsync(CancellationToken.None);
        Assert.StartsWith("Server=127.0.0.1,12455;User ID=sa;Password=p@ssw0rd1;TrustServerCertificate=true;Database=db3Name", db3ConnectionString);
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public void RunAsContainerAppliesAnnotationsCorrectly(bool annotationsBefore, bool addDatabaseBefore)
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);

        var sql = builder.AddAzureSqlServer("sql");
        IResourceBuilder<AzureSqlDatabaseResource>? db = null;

        if (addDatabaseBefore)
        {
            db = sql.AddDatabase("db1");
        }

        if (annotationsBefore)
        {
            sql.WithAnnotation(new Dummy1Annotation());
            db?.WithAnnotation(new Dummy1Annotation());
        }

        sql.RunAsContainer(c =>
        {
            c.WithAnnotation(new Dummy2Annotation());
        });

        if (!addDatabaseBefore)
        {
            db = sql.AddDatabase("db1");

            if (annotationsBefore)
            {
                // need to add the annotation here in this case becuase it has to be added after the DB is created
                db!.WithAnnotation(new Dummy1Annotation());
            }
        }

        if (!annotationsBefore)
        {
            sql.WithAnnotation(new Dummy1Annotation());
            db!.WithAnnotation(new Dummy1Annotation());
        }

        var sqlResourceInModel = builder.Resources.Single(r => r.Name == "sql");
        var dbResourceInModel = builder.Resources.Single(r => r.Name == "db1");

        Assert.True(sqlResourceInModel.TryGetAnnotationsOfType<Dummy1Annotation>(out var sqlAnnotations1));
        Assert.Single(sqlAnnotations1);

        Assert.True(sqlResourceInModel.TryGetAnnotationsOfType<Dummy2Annotation>(out var sqlAnnotations2));
        Assert.Single(sqlAnnotations2);

        Assert.True(dbResourceInModel.TryGetAnnotationsOfType<Dummy1Annotation>(out var dbAnnotations));
        Assert.Single(dbAnnotations);
    }   

    private sealed class Dummy1Annotation : IResourceAnnotation
    {
    }

    private sealed class Dummy2Annotation : IResourceAnnotation
    {
    }
    
    [Fact]
    public async Task AsAzureSqlDatabaseViaRunMode()
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);

#pragma warning disable CS0618 // Type or member is obsolete
        var sql = builder.AddSqlServer("sql").AsAzureSqlDatabase();
#pragma warning restore CS0618 // Type or member is obsolete
        sql.AddDatabase("db", "dbName");

        var manifest = await AzureManifestUtils.GetManifestWithBicep(sql.Resource);

        Assert.True(sql.Resource.TryGetLastAnnotation<ConnectionStringRedirectAnnotation>(out var connectionStringAnnotation));
        var azureSql = (AzureSqlServerResource)connectionStringAnnotation.Resource;
        azureSql.Outputs["sqlServerFqdn"] = "myserver";

        Assert.Equal("Server=tcp:myserver,1433;Encrypt=True;Authentication=\"Active Directory Default\"", await sql.Resource.GetConnectionStringAsync());
        Assert.Equal("Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\"Active Directory Default\"", sql.Resource.ConnectionStringExpression.ValueExpression);

        var expectedManifest = """
            {
              "type": "azure.bicep.v0",
              "connectionString": "Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\u0022Active Directory Default\u0022",
              "path": "sql.module.bicep"
            }
            """;
        Assert.Equal(expectedManifest, manifest.ManifestNode.ToString());

        await Verify(manifest.BicepText, extension: "bicep");
    }

    [Fact]
    public async Task AsAzureSqlDatabaseViaPublishMode()
    {
        using var builder = TestDistributedApplicationBuilder.Create(DistributedApplicationOperation.Publish, testOutputHelper);

#pragma warning disable CS0618 // Type or member is obsolete
        var sql = builder.AddSqlServer("sql").AsAzureSqlDatabase();
#pragma warning restore CS0618 // Type or member is obsolete
        sql.AddDatabase("db", "dbName");

        var manifest = await AzureManifestUtils.GetManifestWithBicep(sql.Resource);

        Assert.True(sql.Resource.TryGetLastAnnotation<ConnectionStringRedirectAnnotation>(out var connectionStringAnnotation));
        var azureSql = (AzureSqlServerResource)connectionStringAnnotation.Resource;
        azureSql.Outputs["sqlServerFqdn"] = "myserver";

        Assert.Equal("Server=tcp:myserver,1433;Encrypt=True;Authentication=\"Active Directory Default\"", await sql.Resource.GetConnectionStringAsync());
        Assert.Equal("Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\"Active Directory Default\"", sql.Resource.ConnectionStringExpression.ValueExpression);

        var expectedManifest = """
            {
              "type": "azure.bicep.v0",
              "connectionString": "Server=tcp:{sql.outputs.sqlServerFqdn},1433;Encrypt=True;Authentication=\u0022Active Directory Default\u0022",
              "path": "sql.module.bicep"
            }
            """;
        Assert.Equal(expectedManifest, manifest.ManifestNode.ToString());

        await Verify(manifest.BicepText, extension: "bicep");
    }

    [Fact]
    public void AddAsExistingResource_ShouldBeIdempotent_ForAzureSqlServerResource()
    {
        // Arrange
        var sqlResource = new AzureSqlServerResource("test-sql", _ => { });
        var infrastructure = new AzureResourceInfrastructure(sqlResource, "test-sql");

        // Act - Call AddAsExistingResource twice
        var firstResult = sqlResource.AddAsExistingResource(infrastructure);
        var secondResult = sqlResource.AddAsExistingResource(infrastructure);

        // Assert - Both calls should return the same resource instance, not duplicates
        Assert.Same(firstResult, secondResult);
    }

    [Fact]
    public async Task AddAsExistingResource_RespectsExistingAzureResourceAnnotation_ForAzureSqlServerResource()
    {
        using var builder = TestDistributedApplicationBuilder.Create(testOutputHelper);
        var existingName = builder.AddParameter("existing-sql-name");
        var existingResourceGroup = builder.AddParameter("existing-sql-rg");

        var sql = builder.AddAzureSqlServer("test-sql")
            .AsExisting(existingName, existingResourceGroup);

        var module = builder.AddAzureInfrastructure("mymodule", infra =>
        {
            _ = sql.Resource.AddAsExistingResource(infra);
        });

        var (manifest, bicep) = await AzureManifestUtils.GetManifestWithBicep(module.Resource, skipPreparer: true);

        await Verify(manifest.ToString(), "json")
             .AppendContentAsFile(bicep, "bicep");
    }
    
    [UnsafeAccessor(UnsafeAccessorKind.Method, Name = "ExecuteBeforeStartHooksAsync")]
    private static extern Task ExecuteBeforeStartHooksAsync(DistributedApplication app, CancellationToken cancellationToken);
}