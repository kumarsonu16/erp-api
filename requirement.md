# MASTER PROJECT SPECIFICATION
# IT ASSET ERP + CRM + E-COMMERCE PLATFORM

## 1. PROJECT OBJECTIVE

Build a complete IT Hardware Business Management Platform consisting of three independent applications:

1. Internal CRM Frontend
2. CRM Backend / API
3. Customer-facing E-commerce and Lead Generation Website

The platform will manage the complete business lifecycle:

Vendor Management → Purchase → Invoice Upload → AI Invoice Extraction → Inventory → Sales → Quotation → Proforma Invoice → Sales Order → Shipping → Customer Invoice → Payment Collection → Accounting → GST / TDS Reporting.

The customer website will connect with the same backend to display products, accept online purchases, receive quotation requests and generate marketing leads.

The project will be developed using Claude Code and deployed on DigitalOcean.

The system must be modular, scalable, secure, maintainable and suitable for a growing IT hardware business in India.

---

## 2. APPLICATION ARCHITECTURE

Create three independent applications, each in its own GitHub repository (erp-api, erp-crm, erp-web). (Updated 2026-11-29; originally one monorepo.)

### Application A: Internal CRM Frontend

Technology:
- React (Vite SPA)
- TypeScript
- Tailwind CSS
- shadcn/ui
- TanStack Query / Table / Router
- React Hook Form + Zod

Domain:
crm.domain.com

Responsibilities:
- Dashboard
- Vendor Management
- Customer Management
- Product Management
- Category Management
- Inventory
- Purchase Management
- Sales Management
- Quotations
- Invoices
- Orders
- Shipping
- Accounts
- Transactions
- Expenses
- GST / TDS
- Employee Management
- Reports
- Settings

### Application B: CRM Backend

Technology:
- Python 3.12
- FastAPI
- PostgreSQL
- SQLAlchemy 2.0 + Alembic migrations
- Pydantic v2
- Redis
- Celery (background jobs; PaddleOCR runs in a separate worker)

The CRM and website consume a TypeScript API client generated from the backend's OpenAPI schema.

Domain:
api.domain.com

Responsibilities:
- REST APIs
- Authentication
- Authorization
- Database management
- Business logic
- Inventory calculations
- Accounting calculations
- GST calculations
- Invoice extraction
- PDF generation
- Notifications
- Audit logs
- Background processing

### Application C: Customer Website

Technology:
- Next.js
- TypeScript
- Tailwind CSS

Domain:
www.domain.com

Responsibilities:
- E-commerce
- Product catalogue
- Product details
- Custom PC Builder
- Shopping Cart
- Checkout
- Customer Registration
- Customer Login
- Request Quotation
- Bulk Order Enquiries
- Landing Pages
- Blog
- SEO
- Lead Generation

All three applications must use the same central PostgreSQL database through the backend.

Never connect the public website directly to PostgreSQL.

---

## 3. MASTER DATA MANAGEMENT

Develop the following master modules.

### 3.1 Vendor Management

Fields:
- Vendor ID
- Vendor Name
- Company Name
- GSTIN
- PAN
- Contact Person
- Mobile Number
- Email
- Billing Address
- Shipping Address
- State
- City
- PIN Code
- Opening Balance
- Payment Terms
- Bank Details
- Vendor Status
- Notes
- Documents

Features:
- Add/Edit/Delete with appropriate permissions
- Vendor transaction history
- Purchase history
- Outstanding payable
- Vendor ledger
- Vendor purchase price history
- Uploaded documents

GSTIN should be validated for format and state code.

### 3.2 Customer Management

Support:
- Individual customers
- Business customers
- Corporate customers
- Dealers
- Resellers

Fields:
- Customer Name
- Company Name
- GSTIN
- PAN
- Contact Person
- Mobile
- Email
- Billing Address
- Shipping Address
- State
- City
- PIN Code
- Credit Limit
- Payment Terms
- Opening Balance
- Lead Source
- Customer Type

Features:
- Customer ledger
- Sales history
- Quotations
- Orders
- Invoices
- Payment history
- Outstanding balance

### 3.3 Category and Subcategory Management

Create a hierarchical category system.

Example:

Computer Components
- Processor
- Motherboard
- RAM
- SSD
- HDD
- Graphics Card
- Cabinet
- CPU Cooler
- Fan
- PSU

Peripherals
- Keyboard
- Mouse
- Monitor
- Webcam
- Speakers

Computers
- Laptop
- Desktop
- Custom PC
- Workstation

Networking
- Router
- Switch
- Access Point
- Network Accessories

Furniture
- Gaming Chair
- Office Chair
- Computer Table

Every category must support multiple subcategories.

Categories and subcategories must be dynamically manageable through CRM.

Do not hardcode categories in the frontend.

### 3.4 HSN / SAC Management

Maintain a separate HSN/SAC master.

Fields:
- HSN/SAC Code
- Description
- GST Rate
- Effective From
- Effective To
- Status

A product should be mapped to the applicable HSN/SAC code.

Do not assume every product in a category has the same HSN.

### 3.5 Brand Management

Examples:
- HP
- Dell
- Lenovo
- ASUS
- MSI
- Intel
- AMD
- Corsair
- Logitech
- Cooler Master

Brand management must be dynamic.

---

## 4. PRODUCT MANAGEMENT

Each product should contain:

- Product ID
- Product Name
- SKU
- Barcode
- Brand
- Category
- Subcategory
- HSN/SAC
- Product Description
- Specifications
- Product Images
- Purchase Price
- Selling Price
- MRP
- GST Rate
- Unit
- Minimum Stock
- Stock Tracking Type
- Warranty Period
- Website Visibility
- SEO Title
- SEO Description
- Product Status

Support two inventory tracking methods:

A. Serialized Inventory:
- Individual serial numbers
- IMEI where applicable
- Warranty information
- Purchase reference
- Stock location

B. Quantity-Based Inventory:
- Total quantity
- Available quantity
- Reserved quantity
- Damaged quantity
- Minimum stock level

Every product should support one of these tracking methods according to its configuration.

---

## 5. INVENTORY MANAGEMENT

Develop a complete inventory management module.

Features:
- Stock Overview
- Stock In
- Stock Out
- Stock Adjustment
- Stock Transfer
- Stock Reservation
- Purchase Returns
- Sales Returns
- Damaged Stock
- Serialized Stock
- Warehouse Management
- Stock Ledger
- Stock Valuation
- Low Stock Alerts
- Product Movement History

IMPORTANT:

Never update stock quantity directly without creating a stock movement record.

Every stock change must generate a stock ledger entry.

Supported movement types:
- Purchase Receipt
- Sales Dispatch
- Purchase Return
- Sales Return
- Manual Adjustment
- Warehouse Transfer
- PC Assembly
- PC Disassembly

Use database transactions to prevent duplicate or inconsistent inventory updates.

Maintain available, reserved and damaged stock separately.

---

## 6. AI PURCHASE INVOICE EXTRACTION

This is a critical module.

The CRM must support uploading vendor invoices in:

- PDF
- JPG
- JPEG
- PNG

### 6.1 Invoice Processing Workflow

Step 1:
Employee uploads a vendor invoice.

Step 2:
Store the original invoice securely.

Step 3:
Extract text and tables using an OCR service.

Step 4:
Use an AI extraction service to convert invoice information into structured JSON.

Step 5:
Validate the extracted data.

Step 6:
Match the vendor with the existing vendor database.

Step 7:
Match invoice products with the existing product catalogue.

Step 8:
Show a complete invoice preview.

Step 9:
Employee reviews and edits information.

Step 10:
Employee clicks Confirm & Post Purchase.

Step 11:
Create purchase invoice, inventory movements, vendor payable and accounting entries atomically.

### 6.2 Extract the Following Vendor Details

- Vendor Name
- Vendor GSTIN
- Vendor Address
- Vendor State
- Vendor State Code
- Vendor Contact Details
- Invoice Number
- Invoice Date
- Due Date
- Place of Supply
- Purchase Order Number
- Delivery Note
- Transport Details
- IRN
- Acknowledgement Number
- Acknowledgement Date

### 6.3 Extract Invoice Line Items

For every product:

- Product Description
- HSN/SAC
- Quantity
- Unit
- Rate
- Discount
- Taxable Value
- CGST Percentage
- CGST Amount
- SGST Percentage
- SGST Amount
- IGST Percentage
- IGST Amount
- Cess
- Total Amount

### 6.4 Extract Invoice Totals

- Total Taxable Value
- Total CGST
- Total SGST
- Total IGST
- Other Charges
- Freight
- Round Off
- Grand Total
- Amount in Words

### 6.5 Extraction Architecture

Create an abstraction called InvoiceExtractionProvider.

Initial implementation:
- PaddleOCR for local OCR.
- Optional Gemini API for intelligent document interpretation.

The OCR and AI providers must be replaceable without changing the purchase management module.

Never hardcode a particular AI provider throughout the application.

Allow configuration through environment variables.

Example:

INVOICE_OCR_PROVIDER=paddleocr
INVOICE_AI_PROVIDER=gemini
GEMINI_API_KEY=

If the AI provider is unavailable, allow manual invoice entry and correction.

### 6.6 Invoice Verification

Show an editable preview containing:

Vendor Details
Invoice Details
Product Details
Tax Breakdown
Grand Total

Show extracted fields alongside their confidence scores wherever supported.

Highlight:
- Low-confidence fields
- Missing information
- GST mismatches
- Incorrect calculations
- Duplicate invoices
- Unknown products
- Unknown vendors

Never automatically post an invoice.

Human approval is mandatory.

### 6.7 Duplicate Invoice Prevention

Check:
- Vendor GSTIN
- Vendor Invoice Number
- Invoice Date

Warn about duplicate purchase invoices before posting.

Use database constraints and idempotency controls to prevent duplicate posting.

### 6.8 Financial Validation

Recalculate:

Taxable Amount = Quantity × Rate - Discount

Invoice Total = Taxable Value + Taxes + Other Charges + Round Off

Validate the extracted totals against calculated totals.

Never silently modify extracted values.

Show differences to the employee.

Store both the original extracted values and employee-corrected values for audit purposes.

---

## 7. PURCHASE MANAGEMENT

Purchase workflow:

Vendor Selection
→ Invoice Upload
→ AI Extraction
→ Invoice Verification
→ Product Matching
→ Purchase Confirmation
→ Inventory Update
→ Vendor Payable Creation
→ Payment Entry

Features:
- Purchase Invoice
- Manual Purchase Entry
- AI Purchase Invoice Upload
- Purchase Order
- Purchase Return
- Debit Note
- Vendor Payments
- Purchase History
- Purchase Price History
- Purchase Reports

Support:
- Cash Purchase
- Credit Purchase
- Partial Payment
- Full Payment

Do not add inventory until the purchase receipt is confirmed.

Support pending and partial goods receipts.

---

## 8. INBOUND SHIPPING MANAGEMENT

Shipping from vendor to business warehouse must be supported.

Initial version will use manual updates only.

Fields:
- Purchase Invoice
- Vendor
- Dispatch Date
- Transporter
- Courier Name
- LR Number
- Docket Number
- Tracking Number
- Vehicle Number
- Expected Delivery Date
- Received Date
- Shipping Charges
- Delivery Status
- Received Quantity
- Shortage
- Damaged Quantity
- Delivery Proof
- Notes

Statuses:
- Pending Dispatch
- Dispatched
- In Transit
- Partially Received
- Received
- Delivered
- Discrepancy Reported

Do not integrate courier APIs initially.

Keep the architecture ready for future integrations.

---

## 9. SALES MANAGEMENT

Sales workflow:

Customer Creation
→ Quotation
→ Proforma Invoice
→ Customer Approval
→ Sales Order
→ Payment Collection
→ Tax Invoice
→ Dispatch
→ Delivery
→ Order Completion

### 9.1 Quotation Management

Features:
- Create Quotation
- Edit Quotation
- Duplicate Quotation
- PDF Generation
- Send via Email
- WhatsApp Sharing
- Quotation Expiry
- Discount Approval
- Convert to Sales Order

### 9.2 Proforma Invoice

Generate a professional proforma invoice.

Include:
- Company Details
- Customer Details
- Product Description
- SKU
- HSN/SAC
- Quantity
- Unit Price
- Discount
- Taxable Value
- CGST
- SGST
- IGST
- Shipping Charges
- Other Charges
- Round Off
- Grand Total
- Payment Terms
- Bank Details

### 9.3 Sales Orders

Features:
- Order Creation
- Quotation Conversion
- Stock Reservation
- Payment Status
- Order Status
- Shipping
- Delivery Tracking
- Invoice Generation
- Sales Returns
- Cancellation

### 9.4 Tax Invoice

Create GST-compliant tax invoices with appropriate document numbering.

Support:
- CGST + SGST
- IGST
- HSN/SAC
- Place of Supply
- GSTIN
- IRN fields where applicable
- QR Code fields where applicable
- Credit Notes
- Debit Notes

Proforma invoices and tax invoices must remain separate document types.

---

## 10. OUTBOUND SHIPPING MANAGEMENT

Shipping from warehouse to customer.

Initially, all information will be entered and updated manually.

Fields:
- Sales Order
- Customer
- Delivery Address
- Dispatch Date
- Transporter
- Courier
- Tracking Number
- LR Number
- Vehicle Number
- Shipping Charges
- Expected Delivery
- Actual Delivery
- Delivery Status
- Proof of Delivery
- Remarks

Statuses:
- Pending
- Ready for Dispatch
- Dispatched
- In Transit
- Out for Delivery
- Delivered
- Failed Delivery
- Returned

The customer website should display delivery status when tracking is enabled.

No courier API integration is required in the first version.

---

## 11. ACCOUNTS AND FINANCIAL MANAGEMENT

Create a proper double-entry accounting architecture.

Modules:

### Account Management
- Multiple Bank Accounts
- Cash Accounts
- Payment Accounts
- Account Transfers
- Opening Balances

### Customer Transactions
- Customer Advance
- Partial Payment
- Full Payment
- Payment Adjustments
- Customer Refund
- Customer Ledger
- Outstanding Receivables

### Vendor Transactions
- Vendor Advance
- Partial Payment
- Full Payment
- Payment Adjustments
- Vendor Refund
- Vendor Ledger
- Outstanding Payables

### Expenses
- Rent
- Salaries
- Electricity
- Internet
- Transportation
- Office Expenses
- Repairs
- Marketing
- Other Expenses

### Financial Reports
- Cash Flow
- Profit & Loss
- Balance Sheet
- Trial Balance
- Account Ledger
- Day Book
- Receivables
- Payables
- Bank Reconciliation

Every financial transaction must have corresponding balanced debit and credit entries.

Do not allow financial transactions to be deleted after posting. Use reversal entries with proper audit history.

---

## 12. GST AND TDS MANAGEMENT

GST:
- Input GST
- Output GST
- CGST Ledger
- SGST Ledger
- IGST Ledger
- ITC
- GST Payable
- Sales Register
- Purchase Register
- HSN-wise Reports
- GSTR-1 Preparation
- GSTR-3B Preparation

TDS:
- TDS Payable
- TDS Receivable
- TDS Entries
- TDS Certificates
- TDS Reports

Keep GST and TDS configuration flexible because applicable rates and compliance rules may change.

Do not assume every purchase invoice has eligible ITC.

Support reconciliation and exception reports.

---

## 13. EMPLOYEE MANAGEMENT AND RBAC

Implement Role-Based Access Control.

Default roles:
- Super Admin
- Admin
- Sales Manager
- Sales Executive
- Purchase Manager
- Inventory Manager
- Accountant
- Employee

Permissions:
- View
- Create
- Edit
- Delete
- Approve
- Export
- Download

Permissions must be configurable.

Maintain activity logs for sensitive operations.

---

## 14. CUSTOMER WEBSITE

Build an independent SEO-friendly e-commerce website.

Pages:
- Home
- Shop
- Laptops
- Desktops
- Gaming PCs
- Workstations
- Computer Components
- Accessories
- Brands
- Product Details
- Custom PC Builder
- Request Quotation
- Bulk Orders
- About Us
- Contact Us
- Blog
- Customer Account
- Cart
- Checkout

Website must retrieve product information from the CRM API.

Product publishing should be controlled by CRM administrators.

Support:
- Public product pricing
- Request Quotation
- Add to Cart
- Checkout
- Customer Registration
- Online Orders
- Customer Enquiries

Payment gateway must be configurable and integrated through a secure provider adapter.

---

## 15. CUSTOM PC BUILDER

Allow customers and internal sales employees to configure custom PCs.

Components:
- Processor
- Motherboard
- RAM
- Graphics Card
- SSD
- HDD
- Cabinet
- PSU
- CPU Cooler
- Fans
- Monitor
- Keyboard
- Mouse

Features:
- Component Compatibility
- Product Selection
- Live Price Calculation
- Availability
- GST Calculation
- Save Configuration
- Request Quotation
- Add to Cart

Inventory deduction must happen according to component stock when the order is fulfilled.

Do not deduct stock merely because a customer views or saves a configuration.

---

## 16. LEAD MANAGEMENT

Every website enquiry should automatically create a CRM lead.

Fields:
- Lead Name
- Mobile
- Email
- Company
- GSTIN
- Requirement
- Interested Products
- Budget
- Lead Source
- Campaign
- Landing Page
- Assigned Employee
- Follow-up Date
- Lead Status

Stages:
- New
- Contacted
- Qualified
- Quotation Sent
- Negotiation
- Converted
- Lost

Include:
- Follow-up Reminders
- Lead Notes
- Lead Activity History
- Conversion Reports
- Campaign Tracking

---

## 17. SEO AND DIGITAL MARKETING

Every product, category, brand and landing page should support:

- SEO Title
- Meta Description
- Canonical URL
- SEO-friendly Slug
- Image Alt Text
- Structured Data
- Open Graph Tags

Implement:
- XML Sitemap
- Robots.txt
- Product Schema
- Organization Schema
- Breadcrumb Schema
- FAQ Schema where appropriate
- Google Analytics 4
- Google Search Console
- Google Tag Manager
- Meta Pixel
- Conversion Tracking

Create an SEO management interface inside CRM.

Support blog publishing and custom landing pages.

---

## 18. DASHBOARD AND REPORTING

Dashboard widgets:

- Total Sales
- Total Purchase
- Gross Profit
- Net Profit
- Total Expenses
- Cash Balance
- Bank Balance
- Receivables
- Payables
- Inventory Valuation
- Low Stock
- Pending Quotations
- Pending Orders
- Purchase Trends
- Sales Trends
- Top Selling Products
- Top Vendors
- Top Customers

Include date filters.

All reports must use consistent backend calculations.

---

## 19. DATABASE DESIGN

Design a normalized PostgreSQL schema.

Important entities:

- Users
- Roles
- Permissions
- Employees
- Vendors
- Customers
- Addresses
- Brands
- Categories
- Subcategories
- HSN Codes
- Products
- Product Variants
- Serial Numbers
- Warehouses
- Stock
- Stock Movements
- Purchase Orders
- Purchase Invoices
- Purchase Invoice Items
- Invoice Documents
- Invoice Extraction Jobs
- Invoice Extraction Results
- Sales Quotations
- Quotation Items
- Proforma Invoices
- Sales Orders
- Sales Order Items
- Tax Invoices
- Tax Invoice Items
- Payments
- Payment Allocations
- Accounts
- Account Transfers
- Journal Entries
- Journal Entry Lines
- Expenses
- Shipping Records
- Leads
- Lead Activities
- Blog Posts
- SEO Metadata
- Audit Logs
- Notifications

Use:
- UUID primary keys
- Foreign keys
- Database indexes
- Appropriate unique constraints
- Decimal types for money
- UTC timestamps
- Explicit document numbering
- Soft deletion where appropriate
- Database transactions for critical operations

Do not use floating-point types for monetary calculations.

Create a detailed ER diagram before implementation.

---

## 20. USER INTERFACE REQUIREMENTS

The CRM should have a modern professional ERP interface.

Design direction:
- Clean dashboard
- Collapsible sidebar
- Searchable data tables
- Filters
- Pagination
- Sorting
- Bulk actions
- Status badges
- Detail drawers
- Confirmation dialogs
- Toast notifications
- Responsive layouts

Prioritize desktop usability because the majority of internal work will happen on desktop.

The website should have a separate customer-focused design system.

Use reusable components.

Avoid unnecessary complexity and excessive animations.

---

## 21. SECURITY AND INFRASTRUCTURE

Hosting:
- DigitalOcean
- PostgreSQL
- DigitalOcean Spaces
- Redis
- SSL
- Automated backups

Security:
- Secure authentication
- RBAC
- API validation
- Rate limiting
- Secure file uploads
- File type validation
- Malware scanning strategy
- Audit logs
- Password hashing
- Environment secrets
- HTTPS
- Database backups

Separate:
- Development
- Staging
- Production

Use GitHub for source control and automated deployment.

Never commit API keys or secrets.

---

## 22. DEVELOPMENT METHODOLOGY

Follow Spec-Driven Development.

Do not attempt to build the entire application in one step.

First create:

1. PROJECT_OVERVIEW.md
2. BUSINESS_REQUIREMENTS.md
3. SYSTEM_ARCHITECTURE.md
4. DATABASE_SCHEMA.md
5. ER_DIAGRAM.md
6. API_SPECIFICATION.md
7. USER_WORKFLOWS.md
8. INVENTORY_SPECIFICATION.md
9. PURCHASE_SPECIFICATION.md
10. SALES_SPECIFICATION.md
11. ACCOUNTING_SPECIFICATION.md
12. INVOICE_AI_SPECIFICATION.md
13. SHIPPING_SPECIFICATION.md
14. WEBSITE_SPECIFICATION.md
15. SECURITY_SPECIFICATION.md
16. TESTING_STRATEGY.md
17. DEVELOPMENT_ROADMAP.md

Every module must have:
- Functional requirements
- Database requirements
- API requirements
- UI requirements
- Business validation rules
- Error handling
- Acceptance criteria
- Automated tests

### IMPLEMENTATION RULES

1. Never implement an entire large module without an approved specification.
2. Never duplicate business logic between frontend and backend.
3. Backend is the source of truth.
4. Never manipulate stock without stock ledger entries.
5. Never post invoices without employee approval.
6. Never create duplicate payments.
7. Never allow unbalanced journal entries.
8. Never calculate GST only on the frontend.
9. Never hardcode categories, brands, HSN codes or GST rates.
10. Never expose confidential CRM APIs to unauthenticated users.
11. Always use database transactions for financial operations.
12. Write unit and integration tests.
13. Maintain audit logs.
14. Maintain API documentation.
15. Use database migrations.
16. Follow modular architecture and reusable code practices.
17. Maintain backward compatibility when possible.
18. Never deploy untested code to production.

---

## 23. DEVELOPMENT PHASES

> UPDATED 2026-11-29: Release order revised. See docs/superpowers/specs/2026-11-29-platform-stack-design.md.
> Release 1 = Foundation → Masters + Inventory → Purchase (manual, then AI upload) → Sales invoicing + Accounts.
> Website (R2), checkout + PC builder (R3), GST returns / TDS / full reports (R4). The phase list below is retained for scope reference.

Phase 1: Architecture and Project Foundation

Phase 2: Authentication, Users and Permissions

Phase 3: Master Management

Phase 4: Product and Inventory Management

Phase 5: Purchase and AI Invoice Extraction

Phase 6: Sales, Quotations and Orders

Phase 7: Shipping Management

Phase 8: Accounts and Financial Management

Phase 9: GST and TDS

Phase 10: Customer Website and E-commerce

Phase 11: Lead Generation and SEO

Phase 12: Reports, Integrations and Automation

Phase 13: Testing, Security and Production Deployment

Complete and test each phase before moving to the next.

---

## 24. FIRST INSTRUCTION TO CLAUDE CODE

You are acting as the Principal Software Architect and Senior Full-Stack Engineer for this project.

Your first task is NOT to start coding.

Read this complete master specification and convert it into a detailed implementation plan.

First:
1. Identify missing requirements.
2. Identify potential business logic conflicts.
3. Design the system architecture.
4. Create the complete database ER diagram.
5. Design the database schema.
6. Define API contracts.
7. Define application folder structures.
8. Create module-wise specifications.
9. Define acceptance criteria.
10. Create a phased implementation roadmap.

Use the attached vendor invoices as sample test documents for the invoice extraction workflow.

Do not assume extracted invoice data is always correct.

The system must support human verification before any financial or inventory posting.

After generating the documentation, present the architecture and unresolved business decisions for review.

Wait for approval before implementing the first development phase.

The objective is to build a reliable, production-ready IT Hardware ERP + CRM + E-commerce platform, not a demo application.