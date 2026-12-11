# APIWatch

APIWatch is an API and website monitoring platform.

## Project Overview

APIWatch is being developed as a modular monolith with a Django backend
and React frontend.

The project follows the APIWatch v1.2.1 specifications.

## Architecture

- Backend: Django and Django REST Framework
- Frontend: React and Vite
- Database: PostgreSQL 16
- Background processing: Celery
- Message broker and caching: Redis
- Reverse proxy: nginx
- Containerization: Docker

## Repository Structure

    APIWatch/
    ├── backend/
    ├── frontend/
    ├── docs/
    ├── docker-compose.yml
    ├── .gitignore
    └── README.md

## Specifications

The authoritative project specifications are maintained in `docs/`:

1. Product Requirements Document
2. Requirements Specification
3. Architecture
4. Database Schema
5. Development Plan

## Development Progress

Current phase: Phase 1 - Foundation

Current task: Task 1.1 - Environment Verification and Repository Setup

## Development Principles

- Follow APIWatch v1.2.1 as the source of truth.
- Implement one task at a time.
- Verify implementations through tests.
- Keep application responsibilities separated.
- Avoid unnecessary infrastructure and abstraction.

## Project Status

Under active development.
