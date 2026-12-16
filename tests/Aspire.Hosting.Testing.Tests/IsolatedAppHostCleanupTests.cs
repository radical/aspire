// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Microsoft.AspNetCore.InternalTesting;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Xunit;

namespace Aspire.Hosting.Testing.Tests;

public class IsolatedAppHostCleanupTests
{
    [Fact]
    public async Task CanceledBuildKeepsStateUntilTheLateHostIsDisposed()
    {
        await using var builder = await CreateBuilderAsync();
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var completeConstruction = new ManualResetEventSlim();
        var disposed = false;
        builder.Services.AddSingleton<IHostLifetime>(_ =>
        {
            entered.SetResult();
            completeConstruction.Wait(TestContext.Current.CancellationToken);
            Assert.True(Directory.Exists(directory));
            return new CleanupTestLifetime(() => Task.CompletedTask, () =>
            {
                Assert.True(Directory.Exists(directory));
                disposed = true;
            });
        });

        using var cts = new CancellationTokenSource();
        var build = builder.BuildAsync(cts.Token);
        Task? disposal = null;
        try
        {
            await entered.Task.DefaultTimeout();
            await cts.CancelAsync();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => build);
            disposal = builder.DisposeAsync().AsTask();
            Assert.False(disposal.IsCompleted);
            Assert.True(Directory.Exists(directory));
        }
        finally
        {
            completeConstruction.Set();
            if (disposal is not null)
            {
                await disposal.DefaultTimeout();
            }
        }

        Assert.True(disposed);
        Assert.False(Directory.Exists(directory));
    }

    [Fact]
    public async Task BuildFailureAfterHostCreationStillDisposesTheHost()
    {
        await using var builder = await CreateBuilderAsync();
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        var disposed = false;
        var buildFailure = new InvalidOperationException("Test build failure.");
        builder.Services.AddSingleton<IHostLifetime>(_ => new CleanupTestLifetime(() => Task.CompletedTask, () =>
        {
            Assert.True(Directory.Exists(directory));
            disposed = true;
        }));
        builder.Services.AddSingleton<ResourceNotificationService>(_ => throw buildFailure);

        Assert.Same(buildFailure, await Assert.ThrowsAsync<InvalidOperationException>(
            () => builder.BuildAsync(TestContext.Current.CancellationToken)).DefaultTimeout());
        await builder.DisposeAsync();

        Assert.True(disposed);
        Assert.False(Directory.Exists(directory));
    }

    [Fact]
    public async Task ShutdownTimeoutDoesNotDeleteStateWhileStopIsRunning()
    {
        await using var builder = await CreateBuilderAsync();
        builder.Services.Configure<HostOptions>(options => options.ShutdownTimeout = TimeSpan.FromMilliseconds(250));
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        var stopEntered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var finishStop = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var disposed = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        builder.Services.AddSingleton<IHostLifetime>(_ => new CleanupTestLifetime(async () =>
        {
            stopEntered.SetResult();
            await finishStop.Task;
        }, () => disposed.SetResult(Directory.Exists(directory))));
        await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);

        var disposal = app.DisposeAsync().AsTask();
        try
        {
            await stopEntered.Task.DefaultTimeout();
            await disposal.DefaultTimeout();
            Assert.True(Directory.Exists(directory));
            Assert.False(disposed.Task.IsCompleted);
        }
        finally
        {
            finishStop.TrySetResult();
        }

        Assert.True(await disposed.Task.DefaultTimeout());
        await WaitForDirectoryDeletionAsync(directory);
    }

    [Fact]
    public async Task DisposingDuringHostStartupWaitsForStartupToUnwind()
    {
        await using var builder = await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(
            new() { IsolateAppHostState = true }, [], TestContext.Current.CancellationToken);
        builder.Services.Configure<HostOptions>(options => options.ShutdownTimeout = TimeSpan.FromMilliseconds(250));
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        var startEntered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var finishStart = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var stopped = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        builder.Services.AddSingleton<IHostLifetime>(_ => new CleanupTestLifetime(
            () =>
            {
                stopped.SetResult();
                return Task.CompletedTask;
            },
            () => Assert.True(Directory.Exists(directory)),
            async cancellationToken =>
            {
                startEntered.SetResult();
                await finishStart.Task;
                cancellationToken.ThrowIfCancellationRequested();
                throw new InvalidOperationException("Test startup must not launch workloads.");
            }));

        await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);
        try
        {
            await startEntered.Task.DefaultTimeout();
            await app.DisposeAsync().AsTask().DefaultTimeout();
            Assert.True(Directory.Exists(directory));
            Assert.False(stopped.Task.IsCompleted);
        }
        finally
        {
            finishStart.TrySetResult();
        }

        await stopped.Task.DefaultTimeout();
        await WaitForDirectoryDeletionAsync(directory);
    }

    [Fact]
    public async Task StopFailureStillDisposesTheHostBeforeDeletingState()
    {
        await using var builder = await CreateBuilderAsync();
        var directory = Path.GetDirectoryName(builder.UserSecretsManager.FilePath)!;
        var disposed = false;
        var stopFailure = new InvalidOperationException("Test stop failure.");
        builder.Services.AddSingleton<IHostLifetime>(_ => new CleanupTestLifetime(() => Task.FromException(stopFailure), () =>
        {
            Assert.True(Directory.Exists(directory));
            disposed = true;
        }));
        await using var app = await builder.BuildAsync(TestContext.Current.CancellationToken);

        Assert.Same(stopFailure, await Assert.ThrowsAsync<InvalidOperationException>(() => app.DisposeAsync().AsTask()).DefaultTimeout());
        Assert.True(disposed);
        Assert.False(Directory.Exists(directory));
    }

    private static Task<IDistributedApplicationTestingBuilder> CreateBuilderAsync() =>
        DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(
            new() { IsolateAppHostState = true }, ["--crash-after-build"], TestContext.Current.CancellationToken);

    private static async Task WaitForDirectoryDeletionAsync(string directory)
    {
        using var timeout = AsyncTestHelpers.CreateDefaultTimeoutTokenSource();
        while (Directory.Exists(directory))
        {
            await Task.Delay(20, timeout.Token);
        }
    }

    private sealed class CleanupTestLifetime(Func<Task> stop, Action onDisposed, Func<CancellationToken, Task>? waitForStart = null) : IHostLifetime, IDisposable
    {
        public Task WaitForStartAsync(CancellationToken cancellationToken) => waitForStart?.Invoke(cancellationToken) ?? Task.CompletedTask;

        public Task StopAsync(CancellationToken cancellationToken) => stop();

        public void Dispose() => onDisposed();
    }
}
