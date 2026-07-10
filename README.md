# HubSpot Contact Export Prototype

> **Retired Venture experiment — historical reference only.**

A Flask prototype for connecting to HubSpot, selecting contact properties, and preparing recurring contact exports.

## What is implemented

- HubSpot OAuth flow and token storage
- Contact-property discovery and selection
- SQLite connection, configuration, cache, and sync-run tables
- Scheduled synchronization attempts
- CSV/export-oriented processing
- Polar checkout integration

## Important limitation

Despite the historical repository name, the inspected code does not establish a complete, verified Google Sheets API integration. A clearer name would be `hubspot-contact-export-prototype` unless a Sheets integration is restored and verified.

## Status

Development stopped on July 10, 2026. The project is not maintained or production-ready. OAuth tokens, refresh behavior, background scheduling, and destination writes require a fresh security and integration review before reuse.

Created as part of the archived Venture product-experiment portfolio.