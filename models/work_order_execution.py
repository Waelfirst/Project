# -*- coding: utf-8 -*-

from odoo import models, fields, api, tools, _
from odoo.exceptions import UserError, ValidationError


class WorkOrderExecution(models.Model):
    _name = 'work.order.execution'
    _description = 'Work Order Execution'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc'

    name = fields.Char(
        string='Execution Reference',
        required=True,
        copy=False,
        readonly=True,
        default=lambda self: _('New'),
        tracking=True
    )
    project_id = fields.Many2one(
        'project.definition',
        string='Project',
        required=True,
        tracking=True
    )
    product_id = fields.Many2one(
        'product.product',
        string='Product',
        required=True,
        tracking=True
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('loaded', 'Work Orders Loaded'),
        ('in_progress', 'In Progress'),
        ('done', 'Done'),
        ('cancelled', 'Cancelled'),
    ], string='Status', default='draft', tracking=True)
    
    work_order_line_ids = fields.One2many(
        'work.order.execution.line',
        'execution_id',
        string='Work Order Lines'
    )
    
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        default=lambda self: self.env.company
    )
    
    notes = fields.Text(string='Notes')
    
    total_components = fields.Integer(
        string='Total Components',
        compute='_compute_totals',
        store=True
    )
    completed_components = fields.Integer(
        string='Completed Components',
        compute='_compute_totals',
        store=True
    )
    in_progress_components = fields.Integer(
        string='In Progress',
        compute='_compute_totals',
        store=True
    )
    
    @api.model
    def create(self, vals):
        if vals.get('name', _('New')) == _('New'):
            vals['name'] = self.env['ir.sequence'].next_by_code('work.order.execution') or _('New')
        return super(WorkOrderExecution, self).create(vals)
    
    @api.depends('work_order_line_ids.production_state')
    def _compute_totals(self):
        for record in self:
            record.total_components = len(record.work_order_line_ids)
            record.completed_components = len(record.work_order_line_ids.filtered(
                lambda l: l.production_state == 'done'
            ))
            record.in_progress_components = len(record.work_order_line_ids.filtered(
                lambda l: l.production_state in ('confirmed', 'progress', 'to_close')
            ))
    
    @api.onchange('project_id')
    def _onchange_project_id(self):
        self.product_id = False
        if self.project_id:
            product_ids = self.project_id.product_line_ids.mapped('product_id').ids
            return {'domain': {'product_id': [('id', 'in', product_ids)]}}
        return {'domain': {'product_id': []}}
    
    def action_load_work_orders(self):
        self.ensure_one()
        
        if not self.product_id or not self.project_id:
            raise UserError(_('Please select Project and Product first!'))
        
        # Clear existing lines
        self.work_order_line_ids.unlink()
        
        # Find material planning for this project and product
        planning = self.env['material.production.planning'].search([
            ('project_id', '=', self.project_id.id),
            ('product_id', '=', self.product_id.id),
            ('state', 'in', ['work_orders_created', 'done'])
        ], limit=1, order='create_date desc')
        
        if not planning:
            # Check if there's a planning in earlier state
            draft_planning = self.env['material.production.planning'].search([
                ('project_id', '=', self.project_id.id),
                ('product_id', '=', self.product_id.id),
            ], limit=1, order='create_date desc')
            
            if draft_planning:
                raise UserError(_(
                    'Material Planning exists but no work orders created yet!\n\n'
                    'Planning: %s\n'
                    'State: %s\n\n'
                    'Please go to Material Planning and create work orders first:\n'
                    'Material Planning → %s → Create Work Orders'
                ) % (draft_planning.name, dict(draft_planning._fields['state'].selection).get(draft_planning.state), draft_planning.name))
            else:
                raise UserError(_(
                    'No Material Planning found for this project and product!\n\n'
                    'Project: %s\n'
                    'Product: %s\n\n'
                    'Please create a Material Planning first:\n'
                    'Material Planning → Create → Select Project & Product → Load Components → Create Work Orders'
                ) % (self.project_id.name, self.product_id.name))
        
        if not planning.production_order_ids:
            raise UserError(_(
                'Material Planning exists but no production orders found!\n\n'
                'Planning: %s\n\n'
                'Please create work orders from Material Planning:\n'
                'Material Planning → %s → Create Work Orders'
            ) % (planning.name, planning.name))
        
        # Get all production orders from planning
        productions = planning.production_order_ids
        
        # Create lines for each production order
        line_vals = []
        for production in productions:
            # Load work orders for this production
            self._load_production_workorders(production)
            
            line_vals.append((0, 0, {
                'component_id': production.product_id.id,
                'quantity': production.product_qty,
                'weight': production.product_id.weight * production.product_qty,
                'production_id': production.id,
            }))
        
        self.write({
            'work_order_line_ids': line_vals,
            'state': 'loaded'
        })
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Success'),
                'message': _('%s work orders loaded successfully!') % len(productions),
                'type': 'success',
                'sticky': False,
            }
        }
    
    def _load_production_workorders(self, production):
        """Load work orders for a production order"""
        # If production doesn't have workorders yet, create them
        if not production.workorder_ids and production.state == 'confirmed':
            production._create_workorder()
    
    def _get_component_products(self):
        """Get component products from latest pricing"""
        pricing = self.env['project.product.pricing'].search([
            ('project_id', '=', self.project_id.id),
            ('product_id', '=', self.product_id.id),
            ('state', 'in', ['confirmed', 'approved'])
        ], order='version desc', limit=1)
        
        if pricing:
            return pricing.component_line_ids.mapped('component_id').ids
        return []
    
    def action_start_selected(self):
        """Start selected work orders"""
        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)
        
        if not selected_lines:
            raise UserError(_('Please select at least one work order to start!'))
        
        for line in selected_lines:
            line.action_start_production()
        
        self.state = 'in_progress'
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Success'),
                'message': _('%s work orders started!') % len(selected_lines),
                'type': 'success',
                'sticky': False,
            }
        }
    
    def action_done(self):
        self.write({'state': 'done'})
    
    def action_cancel(self):
        self.write({'state': 'cancelled'})
    
    def action_export_operations_excel(self):
        """Export operations tracking to Excel"""
        self.ensure_one()
        
        # Prepare data
        operations_data = []
        for line in self.work_order_line_ids:
            for op_line in line.operation_line_ids:
                operations_data.append({
                    'production_order': line.production_id.name,
                    'component': line.component_id.name or line.component_id.display_name,
                    'quantity': line.quantity,
                    'operation': op_line.name,
                    'workcenter': op_line.workcenter_id.name if op_line.workcenter_id else '',
                    'state': dict(op_line._fields['state'].selection).get(op_line.state, op_line.state),
                    'qty_to_produce': op_line.qty_production,
                    'qty_produced': op_line.qty_produced,
                    'progress': op_line.progress_percentage,
                    'expected_duration': op_line.duration_expected,
                    'real_duration': op_line.duration_real,
                    'start_date': op_line.date_start.strftime('%Y-%m-%d %H:%M') if op_line.date_start else '',
                    'finish_date': op_line.date_finished.strftime('%Y-%m-%d %H:%M') if op_line.date_finished else '',
                })
        
        # Create workbook
        try:
            import xlsxwriter
            import io
            import base64
            
            output = io.BytesIO()
            workbook = xlsxwriter.Workbook(output)
            worksheet = workbook.add_worksheet('Operations Tracking')
            
            # Formats
            header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#4CAF50',
                'font_color': 'white',
                'border': 1,
                'align': 'center',
                'valign': 'vcenter'
            })
            
            cell_format = workbook.add_format({
                'border': 1,
                'align': 'left',
                'valign': 'vcenter'
            })
            
            number_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '0.00'
            })
            
            percent_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '0.00"%"'
            })
            
            # Status colors
            status_formats = {
                'Done': workbook.add_format({'border': 1, 'bg_color': '#C8E6C9', 'align': 'center'}),
                'In Progress': workbook.add_format({'border': 1, 'bg_color': '#FFF9C4', 'align': 'center'}),
                'Ready': workbook.add_format({'border': 1, 'bg_color': '#B3E5FC', 'align': 'center'}),
                'Pending': workbook.add_format({'border': 1, 'bg_color': '#F5F5F5', 'align': 'center'}),
                'Cancelled': workbook.add_format({'border': 1, 'bg_color': '#FFCDD2', 'align': 'center'}),
            }
            
            # Headers
            headers = [
                'Production Order', 'Component', 'Quantity', 'Operation', 
                'Work Center', 'State', 'Qty to Produce', 'Qty Produced',
                'Progress %', 'Expected Duration (min)', 'Real Duration (min)',
                'Start Date', 'Finish Date'
            ]
            
            for col, header in enumerate(headers):
                worksheet.write(0, col, header, header_format)
            
            # Data
            row = 1
            for data in operations_data:
                worksheet.write(row, 0, data['production_order'], cell_format)
                worksheet.write(row, 1, data['component'], cell_format)
                worksheet.write(row, 2, data['quantity'], number_format)
                worksheet.write(row, 3, data['operation'], cell_format)
                worksheet.write(row, 4, data['workcenter'], cell_format)
                
                # Status with color
                status = data['state']
                status_fmt = status_formats.get(status, cell_format)
                worksheet.write(row, 5, status, status_fmt)
                
                worksheet.write(row, 6, data['qty_to_produce'], number_format)
                worksheet.write(row, 7, data['qty_produced'], number_format)
                worksheet.write(row, 8, data['progress'], percent_format)
                worksheet.write(row, 9, data['expected_duration'], number_format)
                worksheet.write(row, 10, data['real_duration'], number_format)
                worksheet.write(row, 11, data['start_date'], cell_format)
                worksheet.write(row, 12, data['finish_date'], cell_format)
                
                row += 1
            
            # Column widths
            worksheet.set_column('A:A', 20)  # Production Order
            worksheet.set_column('B:B', 25)  # Component
            worksheet.set_column('C:C', 10)  # Quantity
            worksheet.set_column('D:D', 20)  # Operation
            worksheet.set_column('E:E', 15)  # Work Center
            worksheet.set_column('F:F', 15)  # State
            worksheet.set_column('G:H', 12)  # Quantities
            worksheet.set_column('I:I', 12)  # Progress
            worksheet.set_column('J:K', 15)  # Durations
            worksheet.set_column('L:M', 18)  # Dates
            
            workbook.close()
            output.seek(0)
            
            # Create attachment
            file_data = base64.b64encode(output.read())
            filename = 'Operations_Tracking_%s.xlsx' % self.name
            
            attachment = self.env['ir.attachment'].create({
                'name': filename,
                'datas': file_data,
                'res_model': self._name,
                'res_id': self.id,
                'type': 'binary',
            })
            
            return {
                'type': 'ir.actions.act_url',
                'url': '/web/content/%s?download=true' % attachment.id,
                'target': 'new',
            }
            
        except ImportError:
            raise UserError(_('Please install xlsxwriter library: pip install xlsxwriter'))
    
    def action_open_operations_view(self):
        """Open operations view showing only incomplete operations"""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Work Order Operations'),
            'res_model': 'work.order.operation.line',
            'view_mode': 'tree,form',
            'domain': [
                ('execution_id', '=', self.id),
                ('is_completed', '=', False)
            ],
            'context': {
                'default_execution_id': self.id,
            },
            'target': 'current',
        }
    
    def action_open_production_report(self):
        """Open production progress report"""
        return {
            'type': 'ir.actions.act_window',
            'name': _('Production Progress Report'),
            'res_model': 'production.progress.report',
            'view_mode': 'pivot,graph,tree',
            'context': {
                'search_default_project_id': self.project_id.id,
                'search_default_product_id': self.product_id.id,
            },
            'target': 'current',
        }


class WorkOrderExecutionLine(models.Model):
    _name = 'work.order.execution.line'
    _description = 'Work Order Execution Line'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    execution_id = fields.Many2one(
        'work.order.execution',
        string='Execution',
        required=True,
        ondelete='cascade'
    )
    selected = fields.Boolean(
        string='Select',
        help='Select this line to execute'
    )
    component_id = fields.Many2one(
        'product.product',
        string='Component',
        required=True
    )
    quantity = fields.Float(
        string='Quantity',
        digits='Product Unit of Measure'
    )
    weight = fields.Float(
        string='Weight',
        digits='Stock Weight'
    )
    production_id = fields.Many2one(
        'mrp.production',
        string='Production Order',
        required=True
    )
    production_state = fields.Selection(
        related='production_id.state',
        string='Production State',
        store=True
    )
    
    operation_line_ids = fields.One2many(
        'work.order.operation.line',
        'execution_line_id',
        string='Operations'
    )
    
    current_operation = fields.Char(
        string='Current Operation',
        compute='_compute_current_operation'
    )
    progress_percentage = fields.Float(
        string='Progress %',
        compute='_compute_progress'
    )
    
    @api.depends('production_id', 'production_id.workorder_ids')
    def _compute_current_operation(self):
        for line in self:
            if line.production_id and line.production_id.workorder_ids:
                current_wo = line.production_id.workorder_ids.filtered(
                    lambda w: w.state in ('ready', 'progress')
                )
                if current_wo:
                    line.current_operation = current_wo[0].name
                else:
                    line.current_operation = _('Not Started')
            else:
                line.current_operation = _('No Operations')
    
    @api.depends('production_id', 'production_id.workorder_ids.state')
    def _compute_progress(self):
        for line in self:
            if line.production_id and line.production_id.workorder_ids:
                total = len(line.production_id.workorder_ids)
                done = len(line.production_id.workorder_ids.filtered(
                    lambda w: w.state == 'done'
                ))
                line.progress_percentage = (done / total * 100) if total > 0 else 0
            else:
                line.progress_percentage = 0
    
    @api.onchange('production_id')
    def _onchange_production_id(self):
        if self.production_id:
            # Load operations
            self.operation_line_ids.unlink()
            operation_vals = []
            for workorder in self.production_id.workorder_ids:
                operation_vals.append((0, 0, {
                    'workorder_id': workorder.id,
                    'name': workorder.name,
                    'workcenter_id': workorder.workcenter_id.id,
                    'state': workorder.state,
                    'duration_expected': workorder.duration_expected,
                }))
            self.operation_line_ids = operation_vals
    
    def action_start_production(self):
        """Start production order"""
        self.ensure_one()
        
        if self.production_id.state == 'draft':
            self.production_id.action_confirm()
        
        if self.production_id.state == 'confirmed':
            # Check availability and start
            self.production_id.action_assign()
            
            # Start first work order if exists
            if self.production_id.workorder_ids:
                first_wo = self.production_id.workorder_ids.filtered(
                    lambda w: w.state in ('pending', 'ready')
                )
                if first_wo:
                    first_wo[0].button_start()
    
    def action_next_operation(self):
        """Move to next operation"""
        self.ensure_one()
        
        if not self.production_id.workorder_ids:
            raise UserError(_('No work orders found for this production!'))
        
        # Find current work order
        current_wo = self.production_id.workorder_ids.filtered(
            lambda w: w.state == 'progress'
        )
        
        if current_wo:
            # Finish current and start next
            current_wo[0].button_finish()
            
            next_wo = self.production_id.workorder_ids.filtered(
                lambda w: w.state == 'ready'
            )
            if next_wo:
                next_wo[0].button_start()
        else:
            raise UserError(_('No work order in progress!'))
    
    def action_view_production(self):
        """View production order"""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Production Order'),
            'res_model': 'mrp.production',
            'view_mode': 'form',
            'res_id': self.production_id.id,
            'target': 'current',
        }


class WorkOrderOperationLine(models.Model):
    _name = 'work.order.operation.line'
    _description = 'Work Order Operation Line'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    execution_line_id = fields.Many2one(
        'work.order.execution.line',
        string='Execution Line',
        required=True,
        ondelete='cascade'
    )
    execution_id = fields.Many2one(
        related='execution_line_id.execution_id',
        string='Execution',
        store=True,
        index=True
    )
    component_id = fields.Many2one(
        related='execution_line_id.component_id',
        string='Component',
        store=True
    )
    production_id = fields.Many2one(
        related='execution_line_id.production_id',
        string='Production Order',
        store=True,
        index=True
    )
    workorder_id = fields.Many2one(
        'mrp.workorder',
        string='Work Order',
        index=True
    )
    name = fields.Char(string='Operation', required=True)
    operation_id = fields.Many2one(
        'mrp.routing.workcenter',
        string='Operation',
        related='workorder_id.operation_id',
        store=True
    )
    workcenter_id = fields.Many2one(
        'mrp.workcenter',
        string='Work Center'
    )
    state = fields.Selection(
        related='workorder_id.state',
        string='State',
        store=True
    )
    duration_expected = fields.Float(
        string='Expected Duration (minutes)'
    )
    duration_real = fields.Float(
        related='workorder_id.duration',
        string='Real Duration (minutes)'
    )
    qty_production = fields.Float(
        related='workorder_id.qty_production',
        string='Quantity to Produce',
        store=True
    )
    qty_produced = fields.Float(
        related='workorder_id.qty_produced',
        string='Quantity Produced',
        store=True
    )
    
    # New fields for tracking
    selected = fields.Boolean(
        string='Select',
        help='Select this operation to execute'
    )
    is_completed = fields.Boolean(
        string='Completed',
        compute='_compute_is_completed',
        store=True,
        index=True
    )
    progress_percentage = fields.Float(
        string='Progress %',
        compute='_compute_progress',
        store=True
    )
    date_start = fields.Datetime(
        related='workorder_id.date_start',
        string='Start Date',
        store=True
    )
    date_finished = fields.Datetime(
        related='workorder_id.date_finished',
        string='Finish Date',
        store=True
    )
    
    @api.depends('state')
    def _compute_is_completed(self):
        for record in self:
            record.is_completed = record.state in ('done', 'cancel')
    
    @api.depends('qty_production', 'qty_produced')
    def _compute_progress(self):
        for record in self:
            if record.qty_production:
                record.progress_percentage = (record.qty_produced / record.qty_production) * 100
            else:
                record.progress_percentage = 0.0
    
    def action_open_workorder(self):
        """Open the work order"""
        self.ensure_one()
        if not self.workorder_id:
            raise UserError(_('No work order linked to this operation!'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Work Order'),
            'res_model': 'mrp.workorder',
            'res_id': self.workorder_id.id,
            'view_mode': 'form',
            'target': 'current',
        }
    
    def action_start(self):
        """Start the work order"""
        for record in self:
            if record.workorder_id and record.state in ('pending', 'ready', 'waiting'):
                record.workorder_id.button_start()
    
    def action_finish(self):
        """Finish the work order"""
        for record in self:
            if record.workorder_id and record.state in ('progress', 'to_close'):
                record.workorder_id.button_finish()


class WorkOrderOperationReport(models.Model):
    """Report model for operation-based tracking"""
    _name = 'work.order.operation.report'
    _description = 'Work Order Operation Report'
    _auto = False
    _order = 'production_name, component_name, sequence'

    id = fields.Integer(string='ID', readonly=True)
    execution_id = fields.Many2one('work.order.execution', string='Execution', readonly=True)
    production_id = fields.Many2one('mrp.production', string='Production Order', readonly=True)
    production_name = fields.Char(string='Production Order', readonly=True)
    component_id = fields.Many2one('product.product', string='Component', readonly=True)
    component_name = fields.Char(string='Component', readonly=True)
    workorder_id = fields.Many2one('mrp.workorder', string='Work Order', readonly=True)
    operation_name = fields.Char(string='Operation', readonly=True)
    workcenter_name = fields.Char(string='Work Center', readonly=True)
    sequence = fields.Integer(string='Sequence', readonly=True)
    state = fields.Selection([
        ('pending', 'Pending'),
        ('waiting', 'Waiting'),
        ('ready', 'Ready'),
        ('progress', 'In Progress'),
        ('done', 'Done'),
        ('cancel', 'Cancelled')
    ], string='State', readonly=True)
    qty_production = fields.Float(string='Quantity', readonly=True)
    qty_produced = fields.Float(string='Produced', readonly=True)
    progress_percentage = fields.Float(string='Progress %', readonly=True)
    duration_expected = fields.Float(string='Expected Duration', readonly=True)
    duration_real = fields.Float(string='Real Duration', readonly=True)
    date_start = fields.Datetime(string='Start Date', readonly=True)
    date_finished = fields.Datetime(string='Finish Date', readonly=True)
    
    def init(self):
        tools.drop_view_if_exists(self._cr, 'work_order_operation_report')
        self._cr.execute("""
            CREATE OR REPLACE VIEW work_order_operation_report AS (
                SELECT 
                    wol.id as id,
                    wol.execution_id as execution_id,
                    wel.production_id as production_id,
                    mp.name as production_name,
                    wel.component_id as component_id,
                    COALESCE(pp.default_code, 'Component') as component_name,
                    wol.workorder_id as workorder_id,
                    wol.name as operation_name,
                    mw.name as workcenter_name,
                    wol.sequence as sequence,
                    COALESCE(wol.state, 'pending') as state,
                    0.0 as qty_production,
                    0.0 as qty_produced,
                    0.0 as progress_percentage,
                    COALESCE(wol.duration_expected, 0) as duration_expected,
                    0.0 as duration_real,
                    NULL::timestamp as date_start,
                    NULL::timestamp as date_finished
                FROM work_order_operation_line wol
                LEFT JOIN work_order_execution_line wel ON wol.execution_line_id = wel.id
                LEFT JOIN mrp_production mp ON wel.production_id = mp.id
                LEFT JOIN product_product pp ON wel.component_id = pp.id
                LEFT JOIN mrp_workcenter mw ON wol.workcenter_id = mw.id
            )
        """)

