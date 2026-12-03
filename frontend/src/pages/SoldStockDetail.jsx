import { useEffect, useState, useCallback } from "react";
import { useParams, useNavigate, Link } from "react-router-dom";
import { ArrowLeft, Undo2, ExternalLink, Lock, Store, User, Pencil, Trash2, Printer } from "lucide-react";
import { toast } from "sonner";
import api from "../utils/api";
import { formatNPR, formatOwnership, TRANSFER_STATUS_OPTIONS, getTransferStatusStyle, splitSanakhatExpenses, deleteSaleConfirm } from "../utils/helpers";
import { ReturnModal } from "./VehicleModals";
import SaleDetail from "./SaleDetail";
import SaleVehicleModal from "./SaleVehicleModal";
import BookingReceipt from "../components/BookingReceipt";
import { WithdrawBookingModal } from "../components/BookingModals";
import HoverADDate from "../components/HoverADDate";
import WarrantyHistory from "../components/WarrantyHistory";
import { useAuth } from "../context/AuthContext";
import useGoBack from "../hooks/useGoBack";
import { canEditSaleStatuses, canEditSales } from "../utils/permissions";
import BSDatePicker from "../components/BSDatePicker";

const daysToSell = (v) => {
  if (!v.purchase_date || !v.sold_date) return null;
  const diff = Math.round((new Date(v.sold_date) - new Date(v.purchase_date)) / 86400000);
  return diff >= 0 ? diff : null;
};

const Row = ({ label, children }) => (
  <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-1.5 sm:gap-3 py-2 border-b border-slate-50 last:border-0">
    <span className="text-sm text-slate-500 shrink-0">{label}</span>
    {children}
  </div>
);

// A sold vehicle's page (/sales/vehicle/:id). A vehicle that is booked (status "reserved") opens the same page: same header and
// figures and the same Vehicle card, with a Booking card (and the customer) where a sold one has its Sale card, and the
// booking's own buttons (Edit, Receipt, Cancel, Delete) in the header.
export default function SoldStockDetail() {
  const { id } = useParams();
  const navigate = useNavigate();
  const goBack = useGoBack("/sales");
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";
  const isFrontDesk = user?.role === "stock_supervisor";
  const isPartsOnly = user?.role === "parts_supervisor";
  const hideFinancials = isPartsOnly;
  const canEditSale = canEditSales(user?.role);

  const [vehicle, setVehicle] = useState(null);
  const [loading, setLoading] = useState(true);

  const [showReturnModal, setShowReturnModal] = useState(false);
  const [returnForm, setReturnForm] = useState({ refund_amount: "", new_status: "available", notes: "" });
  const [returning, setReturning] = useState(false);
  const [activeSale, setActiveSale] = useState(null);
  const [editTick, setEditTick] = useState(0); // bumped by the Edit button; opens the edit form in the Sale Details section

  const fetchVehicle = useCallback(async () => {
    try {
      const r = await api.get(`/vehicles/${id}`);
      setVehicle(r.data);
    } catch { toast.error("Vehicle not found"); navigate("/sales"); }
    finally { setLoading(false); }
  }, [id, navigate]);

  useEffect(() => { fetchVehicle(); }, [fetchVehicle]);

  // The sale behind this sold vehicle — powers the Edit / Delete Sale actions.
  useEffect(() => {
    if (!canEditSale) return;
    api.get(`/vehicles/${id}/active-sale`).then(r => setActiveSale(r.data)).catch(() => {});
  }, [id, canEditSale]);

  // A booked vehicle: its active booking (deposit, how it was paid, receipt, customer ...) and the form its buttons open.
  const isBooked = vehicle?.status === "reserved";
  const [booking, setBooking] = useState(null);
  const [bookingView, setBookingView] = useState(null); // null | "sale" (the Sale Vehicle form) | "cancel" (the cancel dialog)
  const [receipt, setReceipt] = useState(null);
  const fetchBooking = useCallback(async () => {
    try { setBooking((await api.get("/bookings?status=active")).data.find(b => b.vehicle_id === id) || null); }
    catch { setBooking(null); }
  }, [id]);
  useEffect(() => { if (isBooked) fetchBooking(); else setBooking(null); }, [isBooked, fetchBooking]);

  // The booking was made a sale from here: the page is now the sold vehicle's, with its sale.
  const afterBookingSold = () => {
    fetchVehicle();
    if (canEditSale) api.get(`/vehicles/${id}/active-sale`).then(r => setActiveSale(r.data)).catch(() => {});
  };
  const deleteBooking = async () => {
    if (!booking || !window.confirm("Delete this booking record? Use Cancel instead if the customer is cancelling.")) return;
    try {
      await api.delete(`/bookings/${booking.id}`);
      toast.success("Booking deleted");
      navigate("/sales");
    } catch (err) { toast.error(err.response?.data?.detail || "Failed to delete booking"); }
  };

  // After the sale is edited in place: the vehicle's figures may have moved, or the sale may now be on another vehicle.
  const afterSaleSaved = ({ vehicle_id }) => {
    if (vehicle_id && vehicle_id !== id) { navigate(`/sales/vehicle/${vehicle_id}`, { replace: true }); return; }
    fetchVehicle();
    api.get(`/vehicles/${id}/active-sale`).then(r => setActiveSale(r.data)).catch(() => {});
  };

  const deleteSale = async () => {
    if (!activeSale) return;
    if (!window.confirm(deleteSaleConfirm(activeSale))) return;
    try {
      const r = await api.delete(`/sales/${activeSale.id}`);
      toast.success(r.data?.message || "Sale deleted, vehicle restored");
      navigate("/sales");
    } catch (err) { toast.error(err.response?.data?.detail || "Failed to delete sale"); }
  };

  // Sanakhat status (pending / done) — same field the Sales tab edits. Optimistic.
  const updateSanakhat = async (val) => {
    const prev = vehicle.sanakhat_status;
    setVehicle(v => ({ ...v, sanakhat_status: val }));
    try {
      await api.patch(`/vehicles/${id}/sale-statuses`, { sanakhat_status: val });
      toast.success(`Sanakhat marked ${val === "done" ? "done" : "pending"}`);
    } catch {
      setVehicle(v => ({ ...v, sanakhat_status: prev }));
      toast.error("Couldn't update sanakhat status");
    }
  };

  const updateSanakhatDate = async (date) => {
    const prev = vehicle.sanakhat_date;
    setVehicle(v => ({ ...v, sanakhat_date: date }));
    try {
      await api.patch(`/vehicles/${id}/sale-statuses`, { sanakhat_date: date || "" });
      toast.success("Sanakhat date saved");
    } catch {
      setVehicle(v => ({ ...v, sanakhat_date: prev }));
      toast.error("Couldn't save the Sanakhat date");
    }
  };

  // Name transfer to the buyer. Admins edit it in the Sales list; front desk has no Sales
  // list, so it's offered here for them.
  const updateTransfer = async (val) => {
    const prev = vehicle.ownership_transfer_status;
    setVehicle(v => ({ ...v, ownership_transfer_status: val }));
    try {
      await api.patch(`/vehicles/${id}/sale-statuses`, { ownership_transfer_status: val });
      toast.success(`Transfer marked ${getTransferStatusStyle(val).label}`);
    } catch {
      setVehicle(v => ({ ...v, ownership_transfer_status: prev }));
      toast.error("Couldn't update transfer status");
    }
  };

  const openReturnModal = async () => {
    try {
      const r = await api.get(`/vehicles/${id}/active-sale`);
      setActiveSale(r.data);
      setReturnForm({ refund_amount: "", new_status: "available", notes: "" });
      setShowReturnModal(true);
    } catch (err) { toast.error(err.response?.data?.detail || "No active sale found for this vehicle"); }
  };

  const submitReturn = async (e) => {
    e.preventDefault();
    const amt = Number(returnForm.refund_amount);
    if (returnForm.refund_amount === "" || Number.isNaN(amt) || amt < 0 || amt > (activeSale?.total_amount ?? Infinity)) {
      toast.error("Enter a valid refund amount");
      return;
    }
    setReturning(true);
    try {
      await api.post(`/vehicles/${id}/return`, {
        refund_amount: amt,
        new_status: returnForm.new_status,
        notes: returnForm.notes || null,
      });
      toast.success("Return recorded — vehicle back in stock");
      setShowReturnModal(false);
      navigate("/sales");
    } catch (err) { toast.error(err.response?.data?.detail || "Failed to record return"); }
    finally { setReturning(false); }
  };

  // Sanakhat / re-sanakhat are entered on the sale as extra-expense lines.
  const saleSanakhat = splitSanakhatExpenses(activeSale?.extra_expenses || []);

  if (loading) return <div className="flex items-center justify-center h-64"><div className="animate-spin w-8 h-8 border-4 border-blue-600 border-t-transparent rounded-full" /></div>;
  if (!vehicle) return null;

  return (
    <div className="space-y-5 animate-fade-in">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
        <div className="flex items-center gap-3">
          <button onClick={goBack} aria-label="Back" className="w-11 h-11 flex items-center justify-center hover:bg-slate-100 rounded-lg transition-colors text-slate-500"><ArrowLeft size={18} /></button>
          <div>
            <h1 className="text-2xl font-bold text-slate-900">{vehicle.brand} {vehicle.model}</h1>
            <p className="text-sm text-slate-500">{vehicle.year} · {vehicle.engine_cc}cc · {vehicle.fuel_type}{vehicle.registration_number ? ` · ${vehicle.registration_number}` : ""}</p>
          </div>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {isBooked
            ? <span className="px-2.5 py-1 rounded-full text-xs font-semibold uppercase tracking-wide bg-yellow-100 text-yellow-800" data-testid="booked-status-badge">Booked</span>
            : <span className="px-2.5 py-1 rounded-full text-xs font-semibold uppercase tracking-wide bg-green-100 text-green-800" data-testid="sold-status-badge">Sold</span>}
          {isBooked && booking && (
            <>
              <button onClick={() => setBookingView("sale")} className="flex items-center gap-1.5 px-3 py-2 border border-slate-200 text-slate-700 rounded-lg text-sm font-medium hover:bg-slate-50 transition-colors" data-testid="booking-record-sale-btn"><Pencil size={14} /> Edit</button>
              <button onClick={() => setReceipt(booking)} className="flex items-center gap-1.5 px-3 py-2 border border-slate-200 text-slate-700 rounded-lg text-sm font-medium hover:bg-slate-50 transition-colors" data-testid="booking-receipt-btn"><Printer size={14} /> Receipt</button>
              {canEditSale && <button onClick={() => setBookingView("cancel")} className="flex items-center gap-1.5 px-3 py-2 border border-amber-200 text-amber-700 rounded-lg text-sm font-medium hover:bg-amber-50 transition-colors" data-testid="booking-withdraw-btn"><Undo2 size={14} /> Cancel</button>}
              {isAdmin && <button onClick={deleteBooking} className="flex items-center gap-1.5 px-3 py-2 border border-red-200 text-red-600 rounded-lg text-sm font-medium hover:bg-red-50 transition-colors" data-testid="booking-delete-btn"><Trash2 size={14} /> Delete</button>}
            </>
          )}
          {canEditSale && activeSale && (
            <button onClick={() => setEditTick(t => t + 1)} className="flex items-center gap-1.5 px-3 py-2 border border-slate-200 text-slate-700 rounded-lg text-sm font-medium hover:bg-slate-50 transition-colors" data-testid="edit-sale-btn"><Pencil size={14} /> Edit</button>
          )}
          {isAdmin && vehicle.status === "sold" && (
            <button onClick={openReturnModal} className="flex items-center gap-1.5 px-3 py-2 border border-amber-200 text-amber-700 rounded-lg text-sm font-medium hover:bg-amber-50 transition-colors" data-testid="record-return-btn"><Undo2 size={14} /> Record Return</button>
          )}
          {isAdmin && activeSale && (
            <button onClick={deleteSale} className="flex items-center gap-1.5 px-3 py-2 border border-red-200 text-red-600 rounded-lg text-sm font-medium hover:bg-red-50 transition-colors" data-testid="delete-sale-btn"><Trash2 size={14} /> Delete Sale</button>
          )}
        </div>
      </div>

      {/* Warranty + full job card (service / sanakhat) history */}
      {vehicle.status === "sold" && (
        <WarrantyHistory
          vehicle={vehicle}
          sanakhat={saleSanakhat}
          onChanged={fetchVehicle}
          extraRows={!isAdmin && (
            <Row label="Transfer">
              {canEditSaleStatuses(user?.role) ? (
                <select
                  data-testid="transfer-status-select"
                  value={vehicle.ownership_transfer_status || "pending"}
                  onChange={e => updateTransfer(e.target.value)}
                  className="text-sm font-medium text-slate-900 border border-slate-200 rounded-lg px-2 py-1 bg-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  {TRANSFER_STATUS_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
                </select>
              ) : (
                <span className="text-sm font-medium text-slate-900 sm:text-right">{getTransferStatusStyle(vehicle.ownership_transfer_status).label}</span>
              )}
            </Row>
          )}
        />
      )}

      {/* Amount Summary */}
      <div className="grid grid-cols-2 lg:grid-cols-[repeat(auto-fit,minmax(180px,1fr))] gap-4">
        {[
          isBooked && booking && { label: "Booking Amount", value: formatNPR(booking.booking_amount), bold: true },
          !hideFinancials && { label: "Purchase Price", value: formatNPR(vehicle.purchase_price) },
          { label: "Total Expenses", value: formatNPR(vehicle.total_expenses), clickable: true },
          !isPartsOnly && { label: "Offered Price", value: formatNPR(vehicle.selling_price), bold: true },
          !hideFinancials && { label: isBooked ? "Expected Profit" : "Realized Profit", value: vehicle.expected_profit !== null ? formatNPR(vehicle.expected_profit) : "N/A", highlight: vehicle.profit_margin !== null, profit: true },
        ].filter(Boolean).map(c => (
          <div
            key={c.label}
            onClick={c.clickable ? () => navigate(`/inventory/${id}`, { state: { openTab: "expenses" } }) : undefined}
            data-testid={c.clickable ? "total-expenses-card" : undefined}
            className={`bg-white rounded-xl border border-slate-200 shadow-sm p-4 min-w-0 ${c.clickable ? "cursor-pointer hover:border-blue-300 hover:shadow-md transition-all" : ""}`}
          >
            <div className="text-xs text-slate-500 mb-1 truncate">{c.label}</div>
            <div className={`text-lg font-bold truncate ${c.highlight ? (vehicle.low_margin ? "text-red-600" : "text-green-600") : "text-slate-900"}`} style={{ fontFamily: "Manrope" }}>{c.value}</div>
            {c.profit && vehicle.profit_margin !== null && (
              <div className={`text-xs mt-0.5 ${vehicle.low_margin ? "text-red-500" : "text-green-600"}`}>
                {vehicle.profit_margin}% margin {vehicle.low_margin ? "⚠ Low!" : ""}
              </div>
            )}
          </div>
        ))}
      </div>

      {isAdmin && (
        <div className="bg-purple-50 border border-purple-200 rounded-xl p-4">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-purple-700 uppercase tracking-wide mb-3">
            <Lock size={12} /> Admin Only
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-4">
            <div>
              <div className="text-xs text-slate-500 mb-1">Total Investment</div>
              <div className="text-lg font-bold text-slate-900" style={{ fontFamily: "Manrope" }}>{formatNPR(vehicle.total_investment)}</div>
            </div>
          </div>
        </div>
      )}

      {/* Details */}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div className="bg-white rounded-xl border border-slate-200 shadow-sm p-5">
          <h3 className="text-sm font-bold text-slate-900 mb-1">Vehicle</h3>
          <Row label="Registration"><span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.registration_number || "Not entered"}</span></Row>
          <Row label="Color"><span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.color || "—"}</span></Row>
          <Row label="Condition"><span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.condition || "—"}</span></Row>
          <Row label="Ownership"><span className="text-sm font-medium text-slate-900 sm:text-right">{formatOwnership(vehicle.ownership_number)}</span></Row>
          <Row label="Purchase Source"><span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.purchase_source || "—"}</span></Row>
          <Row label="Name of Source">
            {vehicle.linked_contact_name ? (
              <span className="text-sm font-medium text-slate-900 sm:text-right flex items-center gap-1.5 sm:justify-end">
                {vehicle.linked_contact_type === "customer" ? <User size={13} className="text-slate-400 shrink-0" /> : <Store size={13} className="text-slate-400 shrink-0" />}
                {vehicle.linked_contact_name}
              </span>
            ) : <span className="text-sm font-medium text-slate-900 sm:text-right">—</span>}
          </Row>
        </div>
        {isBooked && booking && (
          <>
            <div className="bg-white rounded-xl border border-slate-200 shadow-sm p-5" data-testid="booking-details">
              <h3 className="text-sm font-bold text-slate-900 mb-1">Booking</h3>
              <Row label="Booking Amount (deposit)"><span className="text-sm font-bold text-green-700 sm:text-right">{formatNPR(booking.booking_amount)}</span></Row>
              <Row label="Paid By"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.payment_method || "—"}</span></Row>
              <Row label="Booking Date"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.booking_date ? <HoverADDate date={booking.booking_date} /> : "—"}</span></Row>
              {booking.receipt_no != null && <Row label="Receipt No."><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.receipt_no}</span></Row>}
              <Row label="Agreed Sale Price"><span className="text-sm font-medium text-slate-900 sm:text-right">{(booking.agreed_price ?? booking.vehicle_selling_price) != null ? formatNPR(booking.agreed_price ?? booking.vehicle_selling_price) : "—"}</span></Row>
              {booking.expected_sale_date && <Row label="Expected Sale Date"><span className="text-sm font-medium text-slate-900 sm:text-right"><HoverADDate date={booking.expected_sale_date} /></span></Row>}
              {booking.created_by && <Row label="Booked By"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.created_by}</span></Row>}
              {booking.notes && <Row label="Notes"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.notes}</span></Row>}
            </div>
            <div className="bg-white rounded-xl border border-slate-200 shadow-sm p-5" data-testid="booking-customer-details">
              <h3 className="text-sm font-bold text-slate-900 mb-1">Customer</h3>
              <Row label="Name"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.customer_name || "—"}</span></Row>
              <Row label="Phone"><span className="text-sm font-medium text-slate-900 sm:text-right">{booking.customer_contact || "—"}</span></Row>
            </div>
          </>
        )}
        {!isBooked && (
        <div className="bg-white rounded-xl border border-slate-200 shadow-sm p-5">
          <h3 className="text-sm font-bold text-slate-900 mb-1">Sale</h3>
          <Row label="Purchase Date"><span className="text-sm font-medium text-slate-900 sm:text-right"><HoverADDate date={vehicle.purchase_date} /></span></Row>
          <Row label="Sold Date"><span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.sold_date ? <HoverADDate date={vehicle.sold_date} /> : "—"}</span></Row>
          <Row label="Days to Sell"><span className="text-sm font-medium text-slate-900 sm:text-right">{daysToSell(vehicle) ?? "—"}</span></Row>
          {canEditSaleStatuses(user?.role) && (
            <Row label="Sanakhat Date">
              <div className="w-44" data-testid="sold-sanakhat-date"><BSDatePicker value={(vehicle.sanakhat_date || "").slice(0, 10)} onChange={updateSanakhatDate} /></div>
            </Row>
          )}
          <Row label="Sanakhat">
            {canEditSaleStatuses(user?.role) ? (
              <select
                data-testid="sanakhat-status-select"
                value={vehicle.sanakhat_status === "done" ? "done" : "pending"}
                onChange={e => updateSanakhat(e.target.value)}
                className="text-sm font-medium text-slate-900 border border-slate-200 rounded-lg px-2 py-1 bg-white focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                <option value="pending">Pending</option>
                <option value="done">Done</option>
              </select>
            ) : (
              <span className="text-sm font-medium text-slate-900 sm:text-right">{vehicle.sanakhat_status === "done" ? "Done" : "Pending"}</span>
            )}
          </Row>
        </div>
        )}
      </div>

      {vehicle.notes && (
        <div className="bg-white rounded-xl border border-slate-200 shadow-sm p-5">
          <h3 className="text-sm font-bold text-slate-900 mb-1">Notes</h3>
          <p className="text-sm text-slate-600">{vehicle.notes}</p>
        </div>
      )}

      {/* The sale itself (buyer, payment, expenses) and its edit form, here instead of on a page of its own. */}
      {canEditSale && activeSale && <SaleDetail embedded saleId={activeSale.id} editTick={editTick} onSaved={afterSaleSaved} />}

      <Link to={`/inventory/${id}`} className="inline-flex items-center gap-1.5 text-sm text-blue-600 hover:underline">
        Open full vehicle record (photos, documents, expenses) <ExternalLink size={13} />
      </Link>

      {/* A booked vehicle's buttons: Edit opens the Sale Vehicle form filled in from the booking, Cancel the cancel dialog */}
      {bookingView === "sale" && booking && <SaleVehicleModal booking={booking} onClose={() => setBookingView(null)} onSaved={afterBookingSold} />}
      {bookingView === "cancel" && booking && <WithdrawBookingModal booking={booking} onClose={() => setBookingView(null)} onSaved={() => navigate("/sales")} />}
      <BookingReceipt booking={receipt} onClose={() => setReceipt(null)} />

      {showReturnModal && (
        <ReturnModal
          onClose={() => setShowReturnModal(false)}
          onSubmit={submitReturn}
          form={returnForm}
          setForm={setReturnForm}
          saving={returning}
          activeSale={activeSale}
        />
      )}
    </div>
  );
}
