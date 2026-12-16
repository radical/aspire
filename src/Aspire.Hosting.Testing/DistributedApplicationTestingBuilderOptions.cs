// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Aspire.Hosting.ApplicationModel;

namespace Aspire.Hosting.Testing;

/// <summary>
/// Options that control how an <see cref="IDistributedApplicationTestingBuilder"/> is created.
/// </summary>
/// <remarks>
/// These options take effect during construction of the underlying distributed application builder.
/// </remarks>
/// <example>
/// The following example creates a testing builder that runs the dashboard:
/// <code lang="csharp">
/// var options = new DistributedApplicationTestingBuilderOptions
/// {
///     EnableDashboard = true
/// };
///
/// var builder = await DistributedApplicationTestingBuilder.CreateAsync&lt;Projects.MyAppHost_AppHost&gt;(options, []);
/// await using var app = await builder.BuildAsync();
/// await app.StartAsync();
///
/// // Open this in a browser to inspect the running application.
/// var dashboardUrl = await app.GetDashboardUrlAsync();
/// </code>
/// </example>
public sealed class DistributedApplicationTestingBuilderOptions
{
    /// <summary>
    /// Gets or sets a value indicating whether the Aspire dashboard runs alongside the application under test.
    /// </summary>
    /// <value>
    /// <see langword="true"/> to run the dashboard; otherwise, <see langword="false"/>.
    /// The default is <see langword="false"/>.
    /// </value>
    /// <remarks>
    /// <para>
    /// When the dashboard runs, it listens on loopback endpoints using dynamically assigned ports, so concurrent
    /// test applications do not compete for a fixed port. Each application generates its own browser token instead
    /// of reusing an ambient dashboard credential. Dashboard instances in the same browser still share the dashboard
    /// authentication cookie, so use separate browser contexts when tests require isolation between dashboards. Use
    /// <see cref="DistributedApplicationHostingTestingExtensions.GetDashboardUrlAsync"/> to obtain a browser-ready
    /// URL for the running dashboard.
    /// </para>
    /// <para>
    /// Enabling the dashboard sets <see cref="ResourceNotificationServiceOptions.DefaultWaitBehavior"/> to
    /// <see cref="WaitBehavior.StopOnResourceUnavailable"/> after AppHost configuration. To use a different default
    /// for <c>WaitFor</c>, configure <see cref="ResourceNotificationServiceOptions"/> through the returned builder
    /// before building the application.
    /// </para>
    /// <para>
    /// The dashboard process remains reachable when a debugger pauses the test process, but resource state changes,
    /// logs, and commands flow through the paused process and do not update until execution resumes.
    /// </para>
    /// </remarks>
    public bool EnableDashboard { get; set; }

    /// <summary>
    /// Gets or sets the operation used when constructing the AppHost. When <see langword="null"/>
    /// (the default), the AppHost determines the operation from its arguments and configuration.
    /// </summary>
    /// <remarks>
    /// A conflicting operation in the AppHost's arguments or configuration causes an
    /// <see cref="InvalidOperationException"/>. Selecting <see cref="DistributedApplicationOperation.Publish"/>
    /// does not select a pipeline step or output path. Pass those independently in the builder arguments,
    /// for example <c>["--Pipeline:Step=publish-manifest", "--Pipeline:OutputPath=./output"]</c>.
    /// </remarks>
    public DistributedApplicationOperation? Operation { get; set; }

    /// <summary>
    /// Gets or sets whether the Aspire store, user secrets and generated parameter values, deployment
    /// state, and local AppHost state (including persistent port allocations) are isolated in a
    /// private directory for each testing builder.
    /// The default is <see langword="false"/>.
    /// </summary>
    /// <remarks>
    /// Developer user secret values are excluded from the resulting AppHost configuration, and the
    /// AppHost does not write to developer secrets stores. In Development, the .NET host may still
    /// read assembly user secrets during construction before their configuration source is removed;
    /// a malformed file can therefore still prevent construction. The private directory is removed
    /// on a best-effort basis when the builder or built application is disposed.
    /// This does not isolate persistent containers, named container volumes, or developer certificate
    /// trust. Use <see cref="ContainerResourceTestingExtensions.WithEphemeralVolumes{T}"/> to opt into
    /// anonymous volumes for a container.
    /// </remarks>
    public bool IsolateAppHostState { get; set; }
}
