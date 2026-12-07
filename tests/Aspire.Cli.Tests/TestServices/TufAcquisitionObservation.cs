// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics.Metrics;
using System.Reflection;
using Tuf;

namespace Aspire.Cli.Tests.TestServices;

internal sealed class TufAcquisitionObservation : IDisposable
{
    private const string RefreshInstrument = "tuf.metadata.refresh.duration";
    private const string TargetInstrument = "tuf.target.get.duration";
    // TUF's default meter uses this public fingerprint; it is not an authenticated publisher identity.
    private static readonly string? s_meterVersion = typeof(TufTelemetry).Assembly
        .GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion;
    private static readonly AsyncLocal<TufAcquisitionObservation?> s_current = new();
    private readonly TufAcquisitionObservation? _previous = s_current.Value;
    private readonly MeterListener _listener = new();
    private readonly object _gate = new();
    private State _state;
    private string? _errorType;
    private Meter? _meter;

    public TufAcquisitionObservation()
    {
        _listener.InstrumentPublished = static (instrument, listener) =>
        {
            if (instrument is Histogram<double> && instrument.Meter.Name == TufTelemetry.MeterName &&
                s_meterVersion is not null && instrument.Meter.Version == s_meterVersion &&
                instrument.Name is RefreshInstrument or TargetInstrument)
            {
                listener.EnableMeasurementEvents(instrument);
            }
        };
        _listener.SetMeasurementEventCallback<double>((instrument, _, tags, _) => Record(instrument, tags));
        s_current.Value = this;
        _listener.Start();
    }

    public string Finish(Type exceptionType)
    {
        lock (_gate)
        {
            var phase = (_state, _errorType == (exceptionType.FullName ?? exceptionType.Name)) switch
            {
                (State.MetadataRefresh, true) => "metadata-refresh",
                (State.DelegatedMetadata, true) => "delegated-metadata",
                (State.TargetFetch, true) => "target-fetch",
                _ => "unknown"
            };
            Reset(State.Closed);
            return phase;
        }
    }

    public void Dispose()
    {
        lock (_gate)
        {
            Reset(State.Closed);
        }

        s_current.Value = _previous;
        _listener.Dispose();
    }

    private void Reset(State state)
    {
        _state = state;
        _errorType = null;
        _meter = null;
    }

    private void Record(Instrument instrument, ReadOnlySpan<KeyValuePair<string, object?>> tags)
    {
        if (!ReferenceEquals(s_current.Value, this))
        {
            return;
        }

        lock (_gate)
        {
            if (_state is State.Closed or State.Invalid)
            {
                return;
            }

            if (instrument.Unit != "s" || (_meter is not null && !ReferenceEquals(_meter, instrument.Meter)))
            {
                Reset(State.Invalid);
                return;
            }

            // Tuf 1.1.0 records refresh before target-get. Only target-fetch failure
            // adds tuf.target.cache_hit=false, before the final error.type=<type> tag.
            string? errorType = null;
            var cacheMiss = false;
            switch (tags)
            {
                case []:
                    break;
                case [{ Key: "error.type", Value: string failure }] when !string.IsNullOrWhiteSpace(failure):
                    errorType = failure;
                    break;
                case [{ Key: "tuf.target.cache_hit", Value: false }, { Key: "error.type", Value: string failure }]
                    when !string.IsNullOrWhiteSpace(failure):
                    errorType = failure;
                    cacheMiss = true;
                    break;
                default:
                    Reset(State.Invalid);
                    return;
            }

            if (_errorType is not null && _errorType != errorType)
            {
                Reset(State.Invalid);
                return;
            }

            _state = (instrument.Name, _state, errorType is not null, cacheMiss) switch
            {
                (RefreshInstrument, State.Start, false, false) => State.RefreshSucceeded,
                (RefreshInstrument, State.Start, true, false) => State.RefreshFailed,
                (TargetInstrument, State.RefreshFailed, true, false) => State.MetadataRefresh,
                (TargetInstrument, State.RefreshSucceeded, true, false) => State.DelegatedMetadata,
                (TargetInstrument, State.RefreshSucceeded, true, true) => State.TargetFetch,
                _ => State.Invalid
            };
            // Retain only the candidate name until we can compare it to the
            // caught exception. Never emit it or keep the raw tag list.
            _errorType = _state is State.Invalid ? null : errorType;
            _meter = _state is State.Invalid ? null : instrument.Meter;
        }
    }

    private enum State
    {
        Start,
        RefreshSucceeded,
        RefreshFailed,
        MetadataRefresh,
        DelegatedMetadata,
        TargetFetch,
        Invalid,
        Closed
    }
}
