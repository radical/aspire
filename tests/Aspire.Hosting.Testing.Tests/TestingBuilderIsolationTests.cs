// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Aspire.Hosting.Pipelines;
using Aspire.Hosting.Pipelines.Internal;
using Microsoft.AspNetCore.InternalTesting;
using Microsoft.Extensions.DependencyInjection;
using Xunit;
using TestingResources = Aspire.Hosting.Testing.Properties.Resources;

namespace Aspire.Hosting.Testing.Tests;

public class TestingBuilderIsolationTests
{
    public enum CreationSurface
    {
        Generic,
        Type,
        AdHoc
    }

    [Theory]
    [InlineData(CreationSurface.Generic)]
    [InlineData(CreationSurface.Type)]
    [InlineData(CreationSurface.AdHoc)]
    public async Task SelectingPublishSetsExecutionModeDuringCreationWithoutChoosingPipelineSettings(CreationSurface surface)
    {
        await using var builder = await CreateBuilderAsync(surface, new() { Operation = DistributedApplicationOperation.Publish },
            ["--Pipeline:Step=custom-step", "--Pipeline:OutputPath=./output"]);

        Assert.True(builder.ExecutionContext.IsPublishMode);
        Assert.Equal("custom-step", builder.Configuration["Pipeline:Step"]);
        Assert.Equal("./output", builder.Configuration["Pipeline:OutputPath"]);
    }

    [Theory]
    [InlineData(CreationSurface.Generic, "--operation", "publish")]
    [InlineData(CreationSurface.Type, "--AppHost:Operation=publish", null)]
    [InlineData(CreationSurface.AdHoc, "--publisher=manifest", null)]
    public async Task SelectingRunRejectsConflictingAppHostConfiguration(CreationSurface surface, string arg, string? value)
    {
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            CreateBuilderAsync(surface, new() { Operation = DistributedApplicationOperation.Run }, value is null ? [arg] : [arg, value]));

        Assert.Contains("requested operation 'run'", exception.Message);
        Assert.Contains("specifies 'Publish'", exception.Message, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("DistributedApplicationTestingBuilderOptions.Operation", exception.Message);
    }

    [Theory]
    [InlineData(null)]
    [InlineData(DistributedApplicationOperation.Publish)]
    public async Task UnsetOrMatchingOperationUsesTheExplicitArgument(DistributedApplicationOperation? operation)
    {
        await using var builder = await CreateBuilderAsync(CreationSurface.Type, new() { Operation = operation }, ["--operation", "PuBliSH"]);

        Assert.True(builder.ExecutionContext.IsPublishMode);
    }

    [Theory]
    [InlineData(CreationSurface.Generic)]
    [InlineData(CreationSurface.Type)]
    [InlineData(CreationSurface.AdHoc)]
    public async Task SelectingPublishPreservesExplicitInspectMode(CreationSurface surface)
    {
        await using var builder = await CreateBuilderAsync(surface, new() { Operation = DistributedApplicationOperation.Publish },
            ["--operation", "inspect"]);

        Assert.True(builder.ExecutionContext.IsPublishMode);
        Assert.Equal("inspect", builder.Configuration["AppHost:Operation"]);
    }

    [Theory]
    [InlineData(CreationSurface.Generic)]
    [InlineData(CreationSurface.Type)]
    [InlineData(CreationSurface.AdHoc)]
    public async Task SelectingPublishWithDashboardUsesExistingPublishModeError(CreationSurface surface)
    {
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            CreateBuilderAsync(surface, new() { Operation = DistributedApplicationOperation.Publish, EnableDashboard = true }, []));

        Assert.Equal(TestingResources.DashboardTestingPublishModeExceptionMessage, exception.Message);
    }

    [Theory]
    [InlineData(CreationSurface.Generic)]
    [InlineData(CreationSurface.Type)]
    [InlineData(CreationSurface.AdHoc)]
    public async Task IsolatingStateOverridesCallerPathsAndCleansUpEachBuilderIndependently(CreationSurface surface)
    {
        var options = new DistributedApplicationTestingBuilderOptions { IsolateAppHostState = true };
        await using var defaults = await CreateBuilderAsync(surface, new(), []);
        var developerStorePath = defaults.Configuration["Aspire:Store:Path"];
        var developerFile = Path.Combine(defaults.AppHostDirectory, $"missing-test-secrets-{Guid.NewGuid():N}.json");
        string[] args = [$"--ASPIRE_SECRETS_FILE={developerFile}", $"--Aspire:Store:Path={developerStorePath}", "--valueless-apphost-switch"];
        await using var first = await CreateBuilderAsync(surface, options, args);
        await using var second = await CreateBuilderAsync(surface, options, args);
        var firstPath = AssertIsolated(first);
        var secondPath = AssertIsolated(second);
        Assert.NotEqual(firstPath, secondPath);
        Assert.NotEqual(developerStorePath, first.Configuration["Aspire:Store:Path"]);
        Assert.Equal(defaults.Environment.ApplicationName, first.Environment.ApplicationName);

        Assert.True(first.UserSecretsManager.TrySetSecret("Parameters:test", "generated-value"));
        Assert.Contains("generated-value", await File.ReadAllTextAsync(first.UserSecretsManager.FilePath, TestContext.Current.CancellationToken));
        Assert.False(File.Exists(second.UserSecretsManager.FilePath));
        Assert.False(File.Exists(developerFile));

        await using (var app = await first.BuildAsync(TestContext.Current.CancellationToken))
        {
            Assert.Equal(Path.Combine(firstPath, "store", ".aspire"), app.Services.GetRequiredService<IAspireStore>().BasePath);
        }

        Assert.False(Directory.Exists(firstPath));
        Assert.True(Directory.Exists(secondPath));
        await second.DisposeAsync();
        Assert.False(Directory.Exists(secondPath));

        static string AssertIsolated(IDistributedApplicationTestingBuilder builder)
        {
            var root = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
            Assert.Equal(Path.Combine(root, "store"), builder.Configuration["Aspire:Store:Path"]);
            Assert.Equal(Path.Combine(root, "secrets.json"), builder.UserSecretsManager.FilePath);
            Assert.Equal(root, Path.GetFullPath(root));
            Assert.True(Directory.Exists(root));
            if (!OperatingSystem.IsWindows())
            {
                var access = File.GetUnixFileMode(root);
                Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, access);
            }

            return root;
        }
    }

    [Fact]
    public async Task IsolatedDirectoryRemainsAvailableUntilAppHostServicesFinishDisposing()
    {
        await using var builder = await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(
            new() { IsolateAppHostState = true }, ["--crash-after-build"]);
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        builder.Services.AddSingleton(_ => new DisposalProbe());
        await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);
        var probe = app.Services.GetRequiredService<DisposalProbe>();

        var disposal = app.DisposeAsync().AsTask();
        try
        {
            await probe.DisposalStarted.Task.DefaultTimeout();
            Assert.True(Directory.Exists(directory));
            Assert.False(disposal.IsCompleted);
        }
        finally
        {
            probe.CompleteDisposal.TrySetResult();
            await disposal.DefaultTimeout();
        }

        Assert.False(Directory.Exists(directory));
    }

    [Fact]
    public async Task IsolatedPublishDoesNotReadOrModifyDeveloperDeploymentState()
    {
        var developerHome = Directory.CreateTempSubdirectory();
        try
        {
            string[] args = [$"--ASPIRE_HOME={developerHome.FullName}", "--environment=Development"];
            await using var identityBuilder = DistributedApplicationTestingBuilder.Create(args);
            var identity = identityBuilder.Configuration["AppHost:DeploymentStatePathSha256"];
            var developerStatePath = FileDeploymentStateManager.GetStatePath(identityBuilder.Configuration, identity, "Development")!;
            Directory.CreateDirectory(Path.GetDirectoryName(developerStatePath)!);
            const string developerState = """{"Parameters":{"state-probe":"developer"}}""";
            File.WriteAllText(developerStatePath, developerState);

            await using var control = DistributedApplicationTestingBuilder.Create([.. args, "--operation=publish"]);
            Assert.Equal("developer", control.Configuration["Parameters:state-probe"]);

            await using var builder = DistributedApplicationTestingBuilder.Create(
                new() { IsolateAppHostState = true, Operation = DistributedApplicationOperation.Publish }, args);
            var root = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
            Assert.Null(builder.Configuration["Parameters:state-probe"]);

            await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);
            var stateManager = app.Services.GetRequiredService<IDeploymentStateManager>();
            var section = await stateManager.AcquireSectionAsync("Parameters", TestContext.Current.CancellationToken);
            Assert.Empty(section.Data);
            section.Data["state-probe"] = "isolated";
            await stateManager.SaveSectionAsync(section, TestContext.Current.CancellationToken);

            Assert.StartsWith(root + Path.DirectorySeparatorChar, stateManager.StateFilePath);
            var saved = await stateManager.AcquireSectionAsync("Parameters", TestContext.Current.CancellationToken);
            Assert.Equal("isolated", saved.Data["state-probe"]!.GetValue<string>());
            Assert.Equal(developerState, File.ReadAllText(developerStatePath));
        }
        finally
        {
            developerHome.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task IsolatedStoresStayPrivateAfterAppHostConfigurationChanges()
    {
        var outside = Directory.CreateTempSubdirectory();
        try
        {
            await using var builder = DistributedApplicationTestingBuilder.Create(new() { IsolateAppHostState = true }, []);
            var root = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
            var appHostDirectory = builder.AppHostDirectory;
            builder.Configuration["Aspire:Store:Path"] = outside.FullName;
            builder.Configuration["AppHost:Directory"] = outside.FullName;

            await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);
            Assert.Equal(appHostDirectory, builder.AppHostDirectory);
            Assert.Equal(Path.Combine(root, "store", ".aspire"), app.Services.GetRequiredService<IAspireStore>().BasePath);
            var state = app.Services.GetRequiredService<AppHostLocalStateStore>();
            state.Update("test", _ => System.Text.Json.Nodes.JsonValue.Create("isolated"));
            Assert.Equal("isolated", state.Read("test", value => value?.GetValue<string>(), defaultValue: null));
            Assert.Single(Directory.EnumerateFiles(Path.Combine(root, "state"), "*.json"));
            Assert.Empty(outside.EnumerateFileSystemInfos());
        }
        finally
        {
            outside.Delete(recursive: true);
        }
    }

    private static async Task<IDistributedApplicationTestingBuilder> CreateBuilderAsync(
        CreationSurface surface, DistributedApplicationTestingBuilderOptions options, string[] args) =>
        surface switch
        {
            CreationSurface.Generic => await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(options, [.. args, "--crash-after-build"]),
            CreationSurface.Type => await DistributedApplicationTestingBuilder.CreateAsync(typeof(Projects.TestingAppHost1_AppHost), options, [.. args, "--crash-after-build"]),
            CreationSurface.AdHoc => DistributedApplicationTestingBuilder.Create(options, args),
            _ => throw new ArgumentOutOfRangeException(nameof(surface))
        };

    private sealed class DisposalProbe : IAsyncDisposable
    {
        public TaskCompletionSource DisposalStarted { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public TaskCompletionSource CompleteDisposal { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public async ValueTask DisposeAsync()
        {
            DisposalStarted.TrySetResult();
            await CompleteDisposal.Task;
        }
    }
}
