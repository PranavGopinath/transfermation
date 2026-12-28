'use client';

import React from 'react';
import { Button } from './ui/button';
import LoadingSpinner from './LoadingSpinner';

interface PredictionSectionProps {
  predictImpact: () => void;
  predicting: boolean;
  prediction: {
    points_base: number;
    points_with: number;
    delta: number;
    season_target: string;
    season_features_from: string;
    range_level?: number;
    delta_range?: [number, number];
    points_with_range?: [number, number];
  } | null;
  predictionError: string | null;
}

const signed = (v: number) => `${v >= 0 ? '+' : '−'}${Math.abs(v).toFixed(1)}`;

export default function PredictionSection({
  predictImpact,
  predicting,
  prediction,
  predictionError,
}: PredictionSectionProps) {
  return (
    <div className="text-card-foreground rounded-lg shadow-md p-4 sm:p-6 mb-6 w-full">
      <div className="flex items-center gap-4 mb-16">
        <div className="flex-1 h-px bg-border" />
        <p className="text-muted-foreground italic text-sm">
          {"See your predicted transfer impact ... maybe it will happen?"}
        </p>
        <Button
          onClick={predictImpact}
          disabled={predicting}
          className="bg-primary hover:bg-primary/90 text-black cursor-pointer px-8 py-6 text-lg font-serif italic"
        >
          {predicting ? (
            <div className="flex items-center gap-2">
              <LoadingSpinner size="sm" />
              <span>Predicting...</span>
            </div>
          ) : (
            'Impact'
          )}
        </Button>
      </div>

      {predictionError && (
        <div className="mt-4 p-4 rounded-lg bg-destructive/10 border border-destructive/20">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <div className="w-2 h-2 rounded-full bg-destructive"></div>
              <h3 className="text-sm font-semibold text-destructive">Prediction Failed</h3>
            </div>
          </div>
          <p className="text-sm text-destructive/80 mt-2">{predictionError}</p>
        </div>
      )}

      {prediction && (
        <div className="mt-4 p-3 sm:p-4 rounded-lg" style={{ background: 'var(--gradient-prediction)' }}>
          <h3 className="text-base sm:text-lg font-semibold text-foreground mb-3">Predicted Team Points Impact</h3>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 sm:gap-4">
            <div className="text-center">
              <div className="text-2xl sm:text-3xl font-bold text-primary">{prediction.points_base?.toFixed ? prediction.points_base.toFixed(1) : prediction.points_base}</div>
              <div className="text-xs sm:text-sm text-foreground">Baseline Points</div>
            </div>
            <div className="text-center">
              <div className="text-2xl sm:text-3xl font-bold text-primary">{prediction.points_with?.toFixed ? prediction.points_with.toFixed(1) : prediction.points_with}</div>
              <div className="text-xs sm:text-sm text-foreground">With Transfer</div>
              {prediction.points_with_range && (
                <div className="text-xs text-muted-foreground mt-1">
                  likely {prediction.points_with_range[0].toFixed(0)}–{prediction.points_with_range[1].toFixed(0)}
                </div>
              )}
            </div>
            <div className="text-center">
              <div className={`text-2xl sm:text-3xl font-bold ${prediction.delta >= 0 ? 'text-primary' : 'text-destructive'}`}>{prediction.delta?.toFixed ? prediction.delta.toFixed(1) : prediction.delta}</div>
              <div className="text-xs sm:text-sm text-foreground">Delta (± points)</div>
              {prediction.delta_range && (
                <div className="text-xs text-muted-foreground mt-1">
                  range {signed(prediction.delta_range[0])} to {signed(prediction.delta_range[1])}
                </div>
              )}
            </div>
          </div>
          {prediction.delta_range && (
            <p className="mt-3 text-xs text-muted-foreground">
              Ranges are {Math.round((prediction.range_level ?? 0.8) * 100)}%: the delta range is how sure the model is
              about this transfer; the points range is where season totals typically land.
              {prediction.delta_range[0] < 0 && prediction.delta_range[1] > 0 &&
                ' The delta range includes 0, so the model sees no clear effect either way.'}
            </p>
          )}
          <div className="mt-2 text-xs sm:text-sm text-foreground">Season: {prediction.season_target}</div>
        </div>
      )}
    </div>
  );
}
