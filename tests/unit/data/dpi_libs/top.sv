
module top;
  import "DPI-C" function int shr_func();
  import "DPI-C" function int arc_func();

  // Constrained randomization: a Verilator with a bundled solver links it.
  class item;
    rand int a;
    constraint a_c { a inside {[1:5]}; }
  endclass

  initial begin
    automatic item it = new;
    $display("RES: shr=%0d arc=%0d", shr_func(), arc_func());
    if (it.randomize() != 0 && it.a >= 1 && it.a <= 5)
      $display("RES: rand ok");
    $finish;
  end

endmodule
