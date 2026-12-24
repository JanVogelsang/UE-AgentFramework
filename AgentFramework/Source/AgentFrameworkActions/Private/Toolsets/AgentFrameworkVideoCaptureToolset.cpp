// Copyright 2026 AgentFramework. All Rights Reserved.

#include "Toolsets/AgentFrameworkVideoCaptureToolset.h"
#include "AgentFrameworkActionUtils.h"
#include "AsyncFunctionResult/AsyncFunctionResultString.h"
#include "AsyncFunctionResult/AsyncFunctionResultUtils.h"
#include "Containers/Ticker.h"
#include "HAL/PlatformTime.h"
#include "JsonObjectConverter.h"
#include "UObject/StrongObjectPtr.h"
#include "VideoCapture/AgentFrameworkVideoCaptureSession.h"

FAgentFrameworkVideoCaptureStartResult UAgentFrameworkVideoCaptureToolset::StartVideoCapture(
	const FString& CaptureTarget,
	int32 Fps,
	int32 MaxWidth,
	float MaxDurationSeconds,
	bool bIncludeUI,
	bool bIncludeAudio,
	const FString& OutputName)
{
	FAgentFrameworkVideoCaptureStartOptions Options;
	Options.CaptureTarget = CaptureTarget;
	Options.Fps = Fps;
	Options.MaxWidth = MaxWidth;
	Options.MaxDurationSeconds = MaxDurationSeconds;
	Options.bIncludeUI = bIncludeUI;
	Options.bIncludeAudio = bIncludeAudio;
	Options.OutputName = OutputName;

	FAgentFrameworkVideoCaptureStartResult Result;
	FString Error;
	if (!FAgentFrameworkVideoCaptureSession::Get().StartCapture(Options, Result, Error))
	{
		UAgentFrameworkActionUtils::RaiseToolError(TEXT("StartVideoCapture"), Error);
		return Result;
	}

	UAgentFrameworkActionUtils::RecordToolExecution(TEXT("StartVideoCapture"), 0.0, true, {});
	return Result;
}

FAgentFrameworkVideoCaptureStopResult UAgentFrameworkVideoCaptureToolset::StopVideoCapture(
	bool bEncodeMp4,
	bool bGenerateContactSheet,
	int32 ContactSheetColumns,
	int32 ContactSheetMaxTiles,
	bool bKeepFrames)
{
	FAgentFrameworkVideoCaptureStopOptions Options;
	Options.bEncodeMp4 = bEncodeMp4;
	Options.bGenerateContactSheet = bGenerateContactSheet;
	Options.ContactSheetColumns = ContactSheetColumns;
	Options.ContactSheetMaxTiles = ContactSheetMaxTiles;
	Options.bKeepFrames = bKeepFrames;

	FAgentFrameworkVideoCaptureStopResult Result;
	FString Error;
	if (!FAgentFrameworkVideoCaptureSession::Get().StopCapture(Options, Result, Error))
	{
		UAgentFrameworkActionUtils::RaiseToolError(TEXT("StopVideoCapture"), Error);
		return Result;
	}

	UAgentFrameworkActionUtils::RecordToolExecution(TEXT("StopVideoCapture"), 0.0, true, {});
	return Result;
}

FAgentFrameworkVideoCaptureStatusResult UAgentFrameworkVideoCaptureToolset::GetVideoCaptureStatus()
{
	return FAgentFrameworkVideoCaptureSession::Get().GetStatus();
}

UAsyncFunctionResultString* UAgentFrameworkVideoCaptureToolset::CaptureViewportClip(
	float DurationSeconds,
	const FString& CaptureTarget,
	int32 Fps,
	int32 MaxWidth,
	bool bIncludeUI,
	bool bIncludeAudio,
	bool bEncodeMp4,
	bool bGenerateContactSheet,
	int32 ContactSheetColumns,
	int32 ContactSheetMaxTiles,
	bool bKeepFrames,
	const FString& OutputName)
{
	const float ClampedDuration = FMath::Clamp(
		DurationSeconds,
		FAgentFrameworkVideoCaptureSession::MinDurationSeconds,
		FAgentFrameworkVideoCaptureSession::MaxClipDurationSeconds);

	FAgentFrameworkVideoCaptureStartOptions StartOptions;
	StartOptions.CaptureTarget = CaptureTarget;
	StartOptions.Fps = Fps;
	StartOptions.MaxWidth = MaxWidth;
	StartOptions.MaxDurationSeconds = ClampedDuration;
	StartOptions.bIncludeUI = bIncludeUI;
	StartOptions.bIncludeAudio = bIncludeAudio;
	StartOptions.OutputName = OutputName;

	FAgentFrameworkVideoCaptureStartResult StartResult;
	FString StartError;
	if (!FAgentFrameworkVideoCaptureSession::Get().StartCapture(StartOptions, StartResult, StartError))
	{
		UAgentFrameworkActionUtils::RecordToolExecution(TEXT("CaptureViewportClip"), 0.0, false, { StartError });
		return UE::AsyncFunctionResult::MakeErrorResult<UAsyncFunctionResultString>(StartError);
	}

	struct FClipWaitState
	{
		TStrongObjectPtr<UAsyncFunctionResultString> ResultStrong;
		FAgentFrameworkVideoCaptureStopOptions StopOptions;
		double StartTimeSeconds = 0.0;
		double TargetDurationSeconds = 5.0;
	};

	TSharedRef<FClipWaitState> State = MakeShared<FClipWaitState>();
	UAsyncFunctionResultString* AsyncResult = NewObject<UAsyncFunctionResultString>();
	State->ResultStrong = TStrongObjectPtr<UAsyncFunctionResultString>(AsyncResult);
	State->StopOptions.bEncodeMp4 = bEncodeMp4;
	State->StopOptions.bGenerateContactSheet = bGenerateContactSheet;
	State->StopOptions.ContactSheetColumns = ContactSheetColumns;
	State->StopOptions.ContactSheetMaxTiles = ContactSheetMaxTiles;
	State->StopOptions.bKeepFrames = bKeepFrames;
	State->StartTimeSeconds = FPlatformTime::Seconds();
	State->TargetDurationSeconds = static_cast<double>(ClampedDuration);

	FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateLambda([State](float /*DeltaTime*/) -> bool
	{
		if (IsEngineExitRequested() || GExitPurge || !State->ResultStrong.IsValid())
		{
			FAgentFrameworkVideoCaptureSession::Get().Shutdown();
			State->ResultStrong.Reset();
			return false;
		}

		FAgentFrameworkVideoCaptureSession& Session = FAgentFrameworkVideoCaptureSession::Get();
		if (State->ResultStrong->IsCanceled())
		{
			FAgentFrameworkVideoCaptureStopOptions AbortOpts;
			AbortOpts.bEncodeMp4 = false;
			AbortOpts.bGenerateContactSheet = false;
			AbortOpts.bKeepFrames = false;
			FAgentFrameworkVideoCaptureStopResult Dummy;
			FString DummyErr;
			Session.StopCapture(AbortOpts, Dummy, DummyErr);
			State->ResultStrong->SetError(TEXT("CaptureViewportClip was canceled."));
			State->ResultStrong.Reset();
			return false;
		}

		const double Elapsed = FPlatformTime::Seconds() - State->StartTimeSeconds;
		if (Elapsed < State->TargetDurationSeconds && Session.IsCapturing())
		{
			return true;
		}

		FAgentFrameworkVideoCaptureStopResult StopResult;
		FString StopError;
		if (!Session.StopCapture(State->StopOptions, StopResult, StopError))
		{
			UAgentFrameworkActionUtils::RecordToolExecution(TEXT("CaptureViewportClip"), Elapsed * 1000000.0, false, { StopError });
			State->ResultStrong->SetError(StopError);
		}
		else
		{
			FString JsonOut;
			FJsonObjectConverter::UStructToJsonObjectString(StopResult, JsonOut);
			UAgentFrameworkActionUtils::RecordToolExecution(TEXT("CaptureViewportClip"), Elapsed * 1000000.0, true, {});
			State->ResultStrong->SetValue(JsonOut);
		}

		State->ResultStrong.Reset();
		return false;
	}), 0.05f);

	return AsyncResult;
}
